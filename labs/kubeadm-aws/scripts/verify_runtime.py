"""Synthetic lab-only probe/API/SSE checks. No credentials or account bodies are printed."""
import base64
from datetime import datetime,timezone
import hashlib
import hmac
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request


def jwt():
 def enc(x):return base64.urlsafe_b64encode(json.dumps(x).encode()).rstrip(b'=')
 now=int(time.time());payload=enc({'alg':'HS256','typ':'JWT'})+b'.'+enc({'iss':'stockspoon','sub':'1','type':'access','iat':now,'exp':now+600})
 return (payload+b'.'+base64.urlsafe_b64encode(hmac.new(os.environ['JWT_SECRET'].encode(),payload,hashlib.sha256).digest()).rstrip(b'=')).decode()


def http(url,auth=False):
 headers={'Cookie':'access_token='+jwt()} if auth else {}
 try:
  with urllib.request.urlopen(urllib.request.Request(url,headers=headers),timeout=8) as r:return r.status,r.read().decode()
 except urllib.error.HTTPError as e:return e.code,''


def redis(*args):
 with socket.create_connection((os.environ['VALKEY_HOST'],6379),timeout=5) as conn:
  values=[str(x).encode() for x in args]
  conn.sendall(f'*{len(values)}\r\n'.encode()+b''.join(f'${len(x)}\r\n'.encode()+x+b'\r\n' for x in values))
  if conn.recv(4096).startswith(b'-'):raise RuntimeError('Synthetic Valkey publication failed')


def publish(marker):
 value=json.dumps({'code':'005930','asks':[{'price':70000,'qty':marker}],'bids':[{'price':69900,'qty':marker}],'timestamp':datetime.now(timezone.utc).isoformat()})
 redis('SET','orderbook:005930',value);redis('PUBLISH','market:orderbooks',value)


def sse(base):
 start=int(time.time())%100000+100000;publish(start)
 failure=[]
 def advance():
  try:
   time.sleep(1);publish(start+1);time.sleep(1);publish(start+2)
  except Exception:failure.append(True)
 worker=threading.Thread(target=advance);worker.start();values=[]
 try:
  with urllib.request.urlopen(base+'/orderbooks/stream?codes=005930',timeout=8) as response:
   assert response.status==200
   for line in response:
    if line.startswith(b'data:'):
     item=json.loads(line.split(b':',1)[1]);values.append(item['asks'][0]['qty'])
     if start in values and start+2 in values:break
 finally:worker.join()
 assert not failure and values[0]==start and start+2 in values
 return {'snapshot_then_live':True,'received_events':len(values),'synthetic':True}


def main():
 results={}
 for name,url in {'be_liveness':'http://backend:8080/actuator/health/liveness','be_readiness':'http://backend:8080/actuator/health/readiness','market_liveness':'http://market:8000/livez','market_readiness':'http://market:8000/readyz','gateway_ping':'http://gateway:8080/ping'}.items():
  status,_=http(url);assert status==200,name;results[name]=status
 for name,base in [('backend','http://backend:8080'),('gateway','http://gateway:8080')]:
  path=base+'/api/v1/users/me/accounts';unauth,_=http(path);assert unauth in [401,403]
  status,body=http(path,True);assert status==200 and '"cash_balance":1000000' in body.replace(' ','')
  results[name+'_account']={'authenticated':status,'unauthenticated':unauth,'synthetic_cash_balance':1000000}
 results['market_sse']=sse('http://market:8000');results['gateway_sse']=sse('http://gateway:8080')
 print(json.dumps({'success':True,'checks':results}))

if __name__=='__main__':
 try:main()
 except Exception as error:
  print(json.dumps({'success':False,'error_type':type(error).__name__,'raw_details_suppressed':True}));raise SystemExit(1)
