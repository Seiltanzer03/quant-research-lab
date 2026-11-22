#!/usr/bin/env python3
"""Public historical Polymarket SPX daily close-to-close Up/Down data.

Research only. No trading credentials, no live orders, no private datasets.
Fetches Gamma exact daily slugs and public Data API v2 outcome-token price series.
Stores every raw timestamp, four fixed Moscow snapshots, explicit missingness,
and provider metadata. Supports partitioning into quarters for bounded Actions.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from zoneinfo import ZoneInfo
import csv
import json
import random
import time
import traceback
import threading
import hashlib
import re

NY = ZoneInfo("America/New_York")
MSK = ZoneInfo("Europe/Moscow")
UA = {"Accept": "application/json", "User-Agent": "QuantResearchLab-public-history/1.0"}
CLOCKS_MSK = ("12:00", "14:00", "15:00", "16:00")
API_GAMMA = "https://gamma-api.polymarket.com"
API_PRICES = "https://data-api.polymarket.com/v2/prices-history"
API_CLOB = "https://clob.polymarket.com/prices-history"

def http_json(url, params=None):
    target = url + ("?" + urlencode(params) if params else "")
    error = ""
    for attempt in range(3):
        try:
            req = Request(target, headers=UA)
            with urlopen(req, timeout=24) as resp:
                data = resp.read(12_000_000)
                return json.loads(data), resp.status, ""
        except HTTPError as e:
            if e.code in (400, 401, 403, 404, 422):
                return None, e.code, str(e)[:150]
            error = f"HTTP {e.code}: {e.reason}"
        except Exception as e:
            error = f"{type(e).__name__}: {str(e)[:130]}"
        if attempt < 2:
            time.sleep(0.6 * (attempt+1))
    return None, 0, error

def aslist(value):
    if isinstance(value, str):
        try:
            value=json.loads(value)
        except (ValueError, TypeError):
            return None
    return value if isinstance(value,list) else None

def exact_gamma(slug):
    statuses=[]
    for route in ("events", "markets"):
        a,code,err=http_json(API_GAMMA+"/"+route, {"slug":slug})
        statuses.append((route,code,err))
        if not isinstance(a,list) or not a:
            continue
        for item in a:
            if route=="events":
                mkts=item.get("markets") or []
                for m in mkts:
                    if m.get("slug")==slug:
                        return m, "events", statuses
                if mkts and len(mkts)==1 and item.get("slug")==slug:
                    return mkts[0], "events", statuses
            else:
                if item.get("slug")==slug:
                    return item,"markets",statuses
    return None, "", statuses

def history_list(obj):
    if isinstance(obj,list):
        return obj
    if not isinstance(obj,dict):
        return []
    for k in ("history","data","prices","items"):
        v=obj.get(k)
        if isinstance(v,list):
            return v
        if isinstance(v,dict):
            for sub in ("history","prices","data"):
                if isinstance(v.get(sub),list):
                    return v[sub]
    return []

def get_price_history(token, begin, end):
    vals,code,err=http_json(API_PRICES,{"token_id":token,"start":begin,"end":end,"fidelity":1})
    results=history_list(vals)
    source="data-v2" if results else ""
    if not results:
        second,code2,err2=http_json(API_CLOB,{"market":token,"startTs":begin,"endTs":end,"fidelity":1})
        alt=history_list(second)
        if alt:
            results=alt
            source="clob"
        else:
            err=f"{err}; clob={code2}:{err2}"
    records=[]
    for r in results:
        try:
            t=int(r.get("t",r.get("timestamp",r.get("time"))))
            price=float(r.get("p",r.get("price")))
            if begin<=t<=end and 0<=price<=1:
                records.append({"timestamp_unix":t,"price":price})
        except (ValueError,TypeError,AttributeError):
            pass
    rec={(x["timestamp_unix"],x["price"]):x for x in records}
    return sorted(rec.values(),key=lambda a:a["timestamp_unix"]),source,err

def iso_utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()

def find_asof(series, moment, allowed_age=600):
    usable=[p for p in series if p["timestamp_unix"]<=moment and moment-p["timestamp_unix"]<=allowed_age and not p.get("suspect_preopen_extreme")]
    return max(usable,key=lambda p:p["timestamp_unix"]) if usable else None

def process(day):
    date_s=day.isoformat()
    slug=f"spx-up-or-down-on-{day.strftime('%B').lower()}-{day.day}-{day.year}"
    market,route,info=exact_gamma(slug)
    base={"date":date_s,"slug":slug,"market_found":bool(market)}
    if not market:
        return base,{**base,"status":"NO_MARKET","gamma_status":str(info)[:500]},[],[],{}
    outcomes=aslist(market.get("outcomes"))
    tokens=aslist(market.get("clobTokenIds") or market.get("clob_token_ids"))
    if not outcomes or not tokens or len(outcomes)!=2 or len(tokens)!=2:
        return base,{**base,"status":"NO_OUTCOME_PAIR","outcomes":str(outcomes),"token_count":len(tokens or [])},[],[],{}
    mapping=dict(zip([str(x).strip().upper() for x in outcomes],[str(t) for t in tokens]))
    if not {"UP","DOWN"}.issubset(mapping):
        return base,{**base,"status":"UNEXPECTED_OUTCOMES","outcomes":str(outcomes)},[],[],{}

    # Do NOT include synthetic future data after expiration in the price history.
    # Use previous evening until 16:15 ET trading day; price series may start earlier.
    start=int((datetime.combine(day,dtime(0,0),tzinfo=NY)-timedelta(days=1)).timestamp())
    end=int(datetime.combine(day,dtime(16,15),tzinfo=NY).timestamp())
    raw=[];all_series={}
    outmeta={}
    for outcome,token in mapping.items():
        pts,source,err=get_price_history(token,start,end)
        for x in pts:
            # In the official API historic data we observed 0/1 *terminal*
            # points at 09:00 ET which encode the future settlement. Exclude
            # 0/1 pre-09:30 ET from as-of sampling, retain flagged raw rows.
            local=datetime.fromtimestamp(x["timestamp_unix"],NY)
            suspect=(x["price"] in (0.0,1.0) and
                     local.date()==day and local.time()<dtime(9,30))
            x["suspect_preopen_extreme"]=int(suspect)
            raw.append({"date":date_s,"market_slug":slug,"outcome":outcome,
                        "token_id":token,"timestamp_unix":x["timestamp_unix"],
                        "timestamp_utc":iso_utc(x["timestamp_unix"]),
                        "price":x["price"],"source":source,
                        "suspect_preopen_extreme":int(suspect)})
        all_series[outcome]=pts
        outmeta[outcome]={"n":len(pts),"source":source,"error":err}

    samples=[]
    for ck in CLOCKS_MSK:
        mtime=datetime.combine(day,dtime.fromisoformat(ck),tzinfo=MSK)
        moment=int(mtime.timestamp())
        record={"date":date_s,"slug":slug,"time_msk":ck,
                "time_utc":mtime.astimezone(timezone.utc).isoformat(),
                "time_et":mtime.astimezone(NY).isoformat()}
        for outcome in ("UP","DOWN"):
            last=find_asof(all_series.get(outcome,[]),moment)
            record[outcome.lower()+"_price"]=last["price"] if last else None
            record[outcome.lower()+"_timestamp_unix"]=last["timestamp_unix"] if last else None
            record[outcome.lower()+"_age_seconds"]=moment-last["timestamp_unix"] if last else None
        record["both_price_10m"]=(record["up_price"] is not None and record["down_price"] is not None)
        record["sum_outcomes"]=(record["up_price"]+record["down_price"]) if record["both_price_10m"] else None
        samples.append(record)

    # Snapshot of market metadata AFTER resolution. It is LABEL information,
    # not a historical trading-time feature.
    prices=aslist(market.get("outcomePrices"))
    settlement=None
    if prices and len(prices)==2:
        try:
            cp={str(k).upper():float(v) for k,v in zip(outcomes,prices)}
            if cp.get("UP")==1 and cp.get("DOWN")==0: settlement="UP"
            if cp.get("DOWN")==1 and cp.get("UP")==0: settlement="DOWN"
            if cp.get("UP")==.5 and cp.get("DOWN")==.5: settlement="TIE"
        except (ValueError,TypeError):
            pass
    description=(market.get("description") or "")
    close_to_close=("closing price" in description.lower() and ("previous" in description.lower() or "prior" in description.lower()))
    meta={"date":date_s,"slug":slug,"market_id":market.get("id"),
          "condition_id":market.get("conditionId"),"outcomes":outcomes,
          "token_ids":mapping,"outcome_prices":prices,"settlement":settlement,
          "closed":market.get("closed"),"end_date":market.get("endDate"),
          "market_start":market.get("startDate"),"description":description[:6500],
          "close_to_close_description":close_to_close,"gamma_route":route}
    status={**base,"status":"OK" if raw else "MARKET_NO_PRICES",
            "n_up":outmeta["UP"]["n"],"n_down":outmeta["DOWN"]["n"],
            "provider_up":outmeta["UP"]["source"],"provider_down":outmeta["DOWN"]["source"],
            "error_up":outmeta["UP"]["error"][:200],"error_down":outmeta["DOWN"]["error"][:200],
            "settlement":settlement,"close_to_close_description":close_to_close,
            "valid_pairs_10m":sum(x["both_price_10m"] for x in samples)}
    return base,status,raw,samples,meta

def write_csv(path,rows):
    if not rows:
        path.write_text("")
        return
    keys=list(dict.fromkeys(k for r in rows for k in r))
    with open(path,"w",newline="",encoding="utf-8") as f:
        w=csv.DictWriter(f,fieldnames=keys)
        w.writeheader();w.writerows(rows)

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--start",required=True)
    ap.add_argument("--end",required=True)
    ap.add_argument("--partition",required=True)
    ap.add_argument("--workers",type=int,default=4)
    args=ap.parse_args()
    root=Path("download_spx_full_history")/args.partition
    root.mkdir(parents=True,exist_ok=True)
    begin=date.fromisoformat(args.start)
    end=date.fromisoformat(args.end)
    days=[];d=begin
    while d<=end:
        if d.weekday()<5:days.append(d)
        d+=timedelta(days=1)
    print("DISCOVERY",args.partition,"dates",len(days),flush=True)
    statuses=[];raw=[];samples=[];meta=[]
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures={pool.submit(process,d):d for d in days}
        for fut in as_completed(futures):
            d=futures[fut]
            try:
                base,st,data,sm,mt=fut.result()
                statuses.append(st);raw.extend(data);samples.extend(sm)
                if mt:meta.append(mt)
                print("DAY",d,st["status"],st.get("n_up",0),st.get("n_down",0),flush=True)
            except Exception as e:
                statuses.append({"date":d.isoformat(),"status":"ERROR","reason":repr(e)})
                print("ERROR",d,str(e)[:200],flush=True)
    statuses.sort(key=lambda x:x["date"])
    raw.sort(key=lambda x:(x["date"],x["outcome"],x["timestamp_unix"]))
    samples.sort(key=lambda x:(x["date"],x["time_msk"]))
    meta.sort(key=lambda x:x["date"])
    write_csv(root/"daily_coverage.csv",statuses)
    write_csv(root/"price_history_raw.csv",raw)
    write_csv(root/"samples_four_MSK_times.csv",samples)
    (root/"market_metadata.json").write_text(json.dumps(meta,ensure_ascii=False,indent=2),encoding="utf-8")
    result={"partition":args.partition,"requested_weekdays":len(days),
            "markets_with_prices":sum(x["status"]=="OK" for x in statuses),
            "markets_found":sum(x.get("market_found",False) for x in statuses),
            "markets_close_to_close_description":sum(x.get("close_to_close_description",False) for x in statuses),
            "raw_price_points":len(raw),
            "suspected_preopen_extremes_flagged":sum(x["suspect_preopen_extreme"] for x in raw),
            "fixed_clock_pairs_within_10min":sum(x["both_price_10m"] for x in samples),
            "independent_days_with_fixed_clock_pairs":len({x["date"] for x in samples if x["both_price_10m"]}),
            "errors":sum(x["status"]=="ERROR" for x in statuses),
            "no_market":sum(x["status"]=="NO_MARKET" for x in statuses),
            "disclaimer":"Public historical mid/price is NOT executable bid/ask. Source as-of not verified. Flagged future resolution-looking preopen extremes never sampled."}
    (root/"SUMMARY.json").write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding="utf-8")
    print("FINAL_RESULT",json.dumps(result,ensure_ascii=False),flush=True)

if __name__=="__main__":
    main()
