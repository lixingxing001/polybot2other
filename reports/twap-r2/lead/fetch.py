"""Download official Binance BTCUSDT 1s data for the contemporaneous quote archive."""
import csv
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import gzip
import hashlib
import io
import json
from pathlib import Path
import subprocess
from zipfile import ZipFile

HERE = Path(__file__).resolve().parent
URL = "https://data.binance.vision/data/spot/daily/klines/BTCUSDT/1s/"
REST = "https://data-api.binance.vision/api/v3/klines"
def read(url):
    return subprocess.check_output(["curl","-fsSL","--retry","3","--max-time","25",url])
def zipday(day):
    name = f"BTCUSDT-1s-2026-11-{day:02}.zip"
    body = read(URL+name)
    h = hashlib.sha256(body).hexdigest()
    assert read(URL+name+".CHECKSUM").decode().split()[0] == h
    with ZipFile(io.BytesIO(body)) as f:
        with f.open(f.namelist()[0]) as raw:
            values = [(int(row[6])//1_000_000, float(row[4])) for row in csv.reader(io.TextIOWrapper(raw))]
    return values, {"url": URL+name, "sha256":h, "count":len(values)}
def chunk(start):
    string = f"?symbol=BTCUSDT&interval=1s&startTime={start}&endTime={start+999999}&limit=1000"
    body=read(REST+string); rows=json.loads(body)
    assert len(rows)==1000 and rows[0][0]==start and rows[-1][0]==start+999000
    return [(int(row[6])//1000, float(row[4])) for row in rows], {"url":REST+string,"sha256":hashlib.sha256(body).hexdigest(),"count":len(rows)}
def main():
    stamp=int(datetime(2026,11,28,tzinfo=timezone.utc).timestamp())*1000
    with ThreadPoolExecutor(max_workers=4) as ex:
        results=list(ex.map(zipday,range(23,28)))
        results.extend(ex.map(chunk,range(stamp,stamp+16*3600000,1000000)))
    records={t:p for rows,_ in results for t,p in rows}
    times=sorted(records)
    assert not any(b-a!=1 for a,b in zip(times,times[1:]))
    with gzip.GzipFile(filename=str(HERE/"binance.csv.gz"),mode="wb",mtime=0) as f:
        for t in times:f.write(f"{t},{records[t]:.8f}\n".encode())
    (HERE/"sources.json").write_text(json.dumps([r for _,r in results],indent=2)+"\n")
    print("seconds",len(times),times[0],times[-1])
if __name__=="__main__":main()
