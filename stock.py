import baostock as bs
import akshare as ak
import pandas as pd
import time
import requests
import os
from flask import Flask, request, jsonify, send_from_directory
from flask_cors import CORS




# ========== 关键修复：pandas 2.0+ 兼容 baostock ==========
if not hasattr(pd.DataFrame, 'append'):
    def _df_append(self, other, ignore_index=False, verify_integrity=False, sort=False):
        return pd.concat([self, other], ignore_index=ignore_index, verify_integrity=verify_integrity, sort=sort)
    pd.DataFrame.append = _df_append
# ========================================================

app = Flask(__name__)
CORS(app)


# 股票列表缓存
stock_list_cache = None


def get_stock_basic_list():
    global stock_list_cache
    if stock_list_cache is not None:
        return stock_list_cache

    # 方案1：baostock query_stock_basic（更快）
    for attempt in range(2):
        try:
            lg = bs.login()
            rs = bs.query_stock_basic()
            df = rs.get_data()
            bs.logout()
            if df is not None and not df.empty and 'code' in df.columns:
                if 'status' in df.columns:
                    df = df[df['status'].astype(str) == '1']
                # 只保留A股（sh./sz.开头，6位数字）
                df = df[df['code'].str.match(r'^(sh|sz)\.\d{6}$', na=False)]
                df['code'] = df['code'].str.slice(3)
                df = df[['code', 'code_name']].rename(columns={'code_name': 'name'})
                stock_list_cache = df
                print(f"baostock获取股票列表成功，共{len(df)}只")
                return stock_list_cache
        except Exception as e:
            print(f"baostock第{attempt+1}次失败:{e}")
            time.sleep(1)

    # 方案2：akshare兜底
    try:
        stock_df = ak.stock_info_a_code_name()
        stock_list_cache = stock_df
        print("akshare兜底获取股票列表成功")
        return stock_list_cache
    except Exception as e:
        print(f"akshare也失败:{e}")
        return pd.DataFrame(columns=['code', 'name'])





def search_stock_by_keyword(keyword: str):
    df = get_stock_basic_list()
    res_df = df[
        df['code'].str.contains(keyword) |
        df['name'].str.contains(keyword)
    ]
    return res_df.to_dict("records")
def get_realtime_quote(code: str):
    """新浪财经实时行情，交易时间内返回当前价"""
    if code.startswith("60") or code.startswith("68"):
        sina_code = "sh" + code
    else:
        sina_code = "sz" + code

    url = f"https://hq.sinajs.cn/list={sina_code}"
    headers = {
        "Referer": "https://finance.sina.com.cn",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    }
    resp = requests.get(url, headers=headers, timeout=5)
    resp.encoding = "gbk"
    text = resp.text

    # 解析返回：var hq_str_sh600000="名称,开盘,昨收,当前价,最高,最低,...,日期,时间";
    start = text.find('"')
    end = text.rfind('"')
    if start == -1 or end == -1:
        return None
    content = text[start+1:end]
    if not content:
        return None
    fields = content.split(",")
    if len(fields) < 32:
        return None

    name = fields[0]
    open_price = float(fields[1])
    pre_close = float(fields[2])
    current = float(fields[3])
    high = float(fields[4])
    low = float(fields[5])
    volume = float(fields[8])
    amount = float(fields[9])
    trade_date = fields[30]
    trade_time = fields[31]

    # 当前价为0说明非交易时间，返回None让后端降级
    if current == 0:
        return None

    change_pct = (current - pre_close) / pre_close * 100

    return {
        "name": name,
        "trade_date": trade_date,
        "trade_time": trade_time,
        "open": open_price,
        "high": high,
        "low": low,
        "close": current,
        "pre_close": pre_close,
        "change_pct": change_pct,
        "vol": volume,
        "amount": amount,
        "is_realtime": True
    }

def get_stock_realtime_info(code: str, retry_times=3):
    """优先新浪实时行情，失败降级到baostock日线"""
    # 先尝试实时行情
    for attempt in range(retry_times):
        try:
            realtime = get_realtime_quote(code)
            if realtime:
                return {
                    "success": True,
                    "spot": {"now": realtime["close"]},
                    "daily": realtime
                }
        except Exception as e:
            print(f"实时行情第{attempt+1}次失败:{e}")
            time.sleep(1)

    # 实时行情失败，降级baostock日线
    print("实时行情不可用，降级到baostock日线")
    if code.startswith("60") or code.startswith("68"):
        bs_code = "sh." + code
    else:
        bs_code = "sz." + code

    for attempt in range(retry_times):
        try:
            lg = bs.login()
            from datetime import datetime, timedelta
            end_date = datetime.now().strftime("%Y-%m-%d")
            start_date = (datetime.now() - timedelta(days=15)).strftime("%Y-%m-%d")
            rs = bs.query_history_k_data_plus(
                bs_code,
                "date,open,high,low,close,preclose,pctChg,volume,amount",
                start_date=start_date,
                end_date=end_date,
                frequency="d", adjustflag="3"
            )
            df = rs.get_data()
            bs.logout()
            if df.empty:
                return {"success": False, "msg": "未查到行情数据"}
            latest = df.iloc[-1]
            daily_data = {
                "trade_date": latest["date"],
                "open": float(latest["open"]),
                "high": float(latest["high"]),
                "low": float(latest["low"]),
                "close": float(latest["close"]),
                "pre_close": float(latest["preclose"]),
                "change_pct": float(latest["pctChg"]),
                "vol": float(latest["volume"]),
                "amount": float(latest["amount"]),
                "is_realtime": False
            }
            return {
                "success": True,
                "spot": {"now": float(latest["close"])},
                "daily": daily_data
            }
        except Exception as e:
            print(f"baostock第{attempt+1}次失败:{e}")
            if attempt < retry_times - 1:
                time.sleep(3)
            else:
                return {"success": False, "msg": f"查询失败:{str(e)}"}
@app.route("/api/search", methods=["POST"])
def api_search():
    data = request.get_json()
    keyword = data.get("keyword", "")
    try:
        res = search_stock_by_keyword(keyword)
        return jsonify({"list": res})
    except Exception as e:
        print(f"搜索异常:{e}")
        # 异常时清空缓存，下次重试
        global stock_list_cache
        stock_list_cache = None
        return jsonify({"list": [], "error": str(e)})
@app.route("/api/query", methods=["POST"])
def api_query():
    data = request.get_json()
    code = data.get("code", "")
    result = get_stock_realtime_info(code)
    return jsonify(result)
@app.route("/api/kline", methods=["POST"])
def api_kline():
    data = request.get_json()
    code = data.get("code", "")
    days = data.get("days", 7)

    if code.startswith("60") or code.startswith("68"):
        bs_code = "sh." + code
    else:
        bs_code = "sz." + code

    try:
        lg = bs.login()
        from datetime import datetime, timedelta
        end_date = datetime.now().strftime("%Y-%m-%d")
        start_date = (datetime.now() - timedelta(days=days * 2 + 10)).strftime("%Y-%m-%d")

        rs = bs.query_history_k_data_plus(
            bs_code,
            "date,open,high,low,close,preclose,pctChg,volume,amount",
            start_date=start_date,
            end_date=end_date,
            frequency="d", adjustflag="3"
        )
        df = rs.get_data()
        bs.logout()

        if df.empty:
            return jsonify({"success": False, "msg": "未查到K线数据"})

        # 取最近N天
        df = df.tail(days)
        records = []
        for _, row in df.iterrows():
            records.append({
                "date": row["date"],
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "pre_close": float(row["preclose"]),
                "change_pct": float(row["pctChg"]),
                "volume": float(row["volume"]),
                "amount": float(row["amount"])
            })
        return jsonify({"success": True, "data": records})
    except Exception as e:
        return jsonify({"success": False, "msg": str(e)})
@app.route("/")
def index():
    return send_from_directory(os.path.dirname(os.path.abspath(__file__)), "stock_app.html")

@app.route("/manifest.json")
def manifest():
    return send_from_directory(os.path.dirname(os.path.abspath(__file__)), "manifest.json")


if __name__ == "__main__":
    # 启动时预加载股票列表，避免第一次搜索超时
    print("正在预加载股票列表...")
    try:
        get_stock_basic_list()
        print("股票列表预加载完成")
    except Exception as e:
        print(f"预加载失败:{e}")
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)


