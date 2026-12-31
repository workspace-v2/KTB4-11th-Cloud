"""Lab-only CNI observation and three-worker network checks; cleans its temporary namespace."""
import json,subprocess,time,sys,os
from pathlib import Path
identity=json.loads(Path("/etc/stockspoon-lab/identity.json").read_text())
if os.geteuid()!=0 or identity["role"]!="control" or not identity["name"].endswith("-cp-1"):
 raise RuntimeError("Dedicated lab CP1 only")
K=['kubectl','--kubeconfig=/etc/kubernetes/admin.conf'];NS='stockspoon-lab-netcheck35'
def run(args,data=None):
 r=subprocess.run(args,input=data,capture_output=True,timeout=240)
 if r.returncode:raise RuntimeError('CNI verification failed at '+args[0]+'; inspect private guest evidence')
 return r.stdout.decode()
def state():
 nodes=json.loads(run(K+['get','nodes','-o','json']))['items'];pods=json.loads(run(K+['get','pods','-n','kube-flannel','-o','json']))['items']
 ready=len(nodes)==6 and len(pods)==6 and all(any(c['type']=='NetworkUnavailable' and c['status']=='False' and c.get('reason')=='FlannelIsUp' for c in n['status']['conditions']) for n in nodes) and all(all(c['ready'] for c in p['status'].get('containerStatuses',[])) for p in pods)
 return nodes,pods,ready
for _ in range(60):
 nodes,pods,ready=state()
 if ready:break
 time.sleep(3)
else:raise RuntimeError('Flannel network condition did not become healthy')
restarts={p['metadata']['uid']:sum(c['restartCount'] for c in p['status']['containerStatuses']) for p in pods}
started=time.monotonic()
for _ in range(12):
 time.sleep(5);nodes,pods,ready=state()
 current={p['metadata']['uid']:sum(c['restartCount'] for c in p['status']['containerStatuses']) for p in pods}
 if not ready or current!=restarts:raise RuntimeError('Flannel became unready/restarted during observation')
workers=[n['metadata']['name'] for n in nodes if 'node-role.kubernetes.io/control-plane' not in n['metadata']['labels']];assert len(workers)==3
image='python@sha256:9d944bbbe74e157fd2489f44c5217fdf29c5edde90a11f1a99626570ae0ce193'
items=[{'apiVersion':'v1','kind':'Namespace','metadata':{'name':NS,'labels':{'app.kubernetes.io/part-of':'stockspoon-lab'}}}]
for i,node in enumerate(workers):
 items.append({'apiVersion':'v1','kind':'Pod','metadata':{'name':'check-'+str(i),'namespace':NS,'labels':{'app':'netcheck'}},'spec':{'nodeSelector':{'kubernetes.io/hostname':node},'automountServiceAccountToken':False,'terminationGracePeriodSeconds':1,'containers':[{'name':'python','image':image,'command':['python','-m','http.server','18080','--bind','0.0.0.0'],'ports':[{'containerPort':18080}],'readinessProbe':{'httpGet':{'path':'/','port':18080},'periodSeconds':2},'resources':{'requests':{'cpu':'10m','memory':'32Mi'},'limits':{'cpu':'100m','memory':'64Mi'}}}]}})
items.append({'apiVersion':'v1','kind':'Service','metadata':{'name':'netcheck','namespace':NS},'spec':{'selector':{'app':'netcheck'},'ports':[{'port':18080,'targetPort':18080}]}})
existing=subprocess.run(K+['get','namespace',NS,'--ignore-not-found=true','-o','json'],capture_output=True,check=True).stdout
if existing.strip():raise RuntimeError('Temporary namespace already exists; inspect before cleanup')
try:
 run(K+['apply','-f','-'],json.dumps({'apiVersion':'v1','kind':'List','items':items}).encode())
 run(K+['wait','-n',NS,'pod','--all','--for=condition=Ready','--timeout=180s'])
 pods=json.loads(run(K+['get','pods','-n',NS,'-o','json']))['items'];assert len(pods)==3
 ips=[p['status']['podIP'] for p in pods]
 for p in pods:
  code='import socket,urllib.request;socket.getaddrinfo("kubernetes.default.svc.cluster.local",443);targets='+repr(['http://'+ip+':18080/' for ip in ips]+['http://netcheck.'+NS+'.svc.cluster.local:18080/'])+';assert all(urllib.request.urlopen(u,timeout=5).status==200 for u in targets);print("checks passed")'
  run(K+['exec','-n',NS,p['metadata']['name'],'--','python','-c',code])
 print(json.dumps({'nodes_with_flannel_network_ready':6,'stable_flannel_pods':6,'restart_increments':0,'observation_seconds':round(time.monotonic()-started),'worker_probe_pods':3,'directed_pod_http_checks':9,'cross_node_http_checks':6,'dns_and_clusterip_checks':3,'success':True}))
finally:
 run(K+['delete','namespace',NS,'--wait=true','--timeout=120s'])
