"""Render isolated lab resources. Caller supplies private inputs; never print secrets."""
import ipaddress
import re

NAMESPACE = 'stockspoon-lab'


def metadata(name):
    return {'name': name, 'namespace': NAMESPACE, 'labels': {'app.kubernetes.io/part-of': 'stockspoon-lab'}}


def immutable(image):
    if not re.fullmatch(r'[a-zA-Z0-9./:_-]+@sha256:[a-f0-9]{64}', image):
        raise ValueError('A pinned image digest is required')
    return image


def environment(ip, credentials):
    if not ipaddress.ip_address(ip).is_private:
        raise ValueError('Private data host required')
    password, jwt = credentials['database'], credentials['jwt']
    if not re.fullmatch('[a-f0-9]{32,128}', password) or not re.fullmatch('[a-f0-9]{64,128}', jwt):
        raise ValueError('Use generated lab credentials')
    be = {'SPRING_DATASOURCE_URL': f'jdbc:mysql://{ip}:3306/stockspoon_lab?useSSL=false&allowPublicKeyRetrieval=true&connectTimeout=1500&socketTimeout=1500',
          'MYSQL_USER': 'lab', 'MYSQL_PASSWORD': password, 'JPA_DDL_AUTO': 'none',
          'REDIS_HOST': ip, 'REDIS_PORT': '6379', 'REDIS_CLUSTER_MODE': 'false', 'REDIS_SSL': 'false',
          'JWT_SECRET': jwt, 'KAKAO_CLIENT_ID': 'lab', 'KAKAO_CLIENT_SECRET': 'lab',
          'KAKAO_REDIRECT_URI': 'https://stockspoon-lab.pattie.cloud/callback',
          'FRONTEND_ORIGIN': 'https://stockspoon-lab.pattie.cloud', 'MARKET_HTTP_BASE_URL': 'http://market:8000',
          'AWS_EC2_METADATA_DISABLED': 'true', 'JAVA_TOOL_OPTIONS': '-Xmx384m',
          'SPRING_DATASOURCE_HIKARI_MAXIMUM_POOL_SIZE': '4', 'SPRING_DATASOURCE_HIKARI_MINIMUM_IDLE': '0',
          'SPRING_DATASOURCE_HIKARI_CONNECTION_TIMEOUT': '1000', 'SPRING_DATASOURCE_HIKARI_VALIDATION_TIMEOUT': '500'}
    for flag in ['REPORT_QUEUE_ENABLED', 'REPORT_DISPATCH_ENABLED', 'AI_REQUEST_QUEUE_ENABLED',
                 'AI_SETUP_DISPATCH_ENABLED', 'ORDER_QUEUE_ENABLED', 'KIWOOM_LEGACY_ENABLED',
                 'KIWOOM_COLLECTOR_ENABLED', 'KIWOOM_STREAM_ENABLED']:
        be[flag] = 'false'
    market = {'MARKET_HTTP_VALKEY_HOST': ip, 'MARKET_HTTP_VALKEY_AUTH_MODE': 'none',
              'MARKET_HTTP_POSTGRES_DSN': f'postgresql+psycopg://lab:{password}@{ip}:5432/market_lab',
              'MARKET_HTTP_POSTGRES_TIMEOUT_SECONDS': '1', 'MARKET_HTTP_QUESTDB_CONF': f'ws::addr={ip}:9000;',
              'MARKET_HTTP_GRACEFUL_SHUTDOWN_SECONDS': '20', 'AWS_EC2_METADATA_DISABLED': 'true',
              'OTEL_TRACES_EXPORTER': 'none', 'OTEL_METRICS_EXPORTER': 'none', 'OTEL_LOGS_EXPORTER': 'none'}
    return be, market


def deployment(name, image, port, live, ready, secret=None, schema=False):
    container = {'name': name, 'image': immutable(image), 'imagePullPolicy': 'IfNotPresent',
                 'ports': [{'containerPort': port}],
                 'resources': {'requests': {'cpu': '100m', 'memory': '256Mi'}, 'limits': {'cpu': '1', 'memory': '768Mi'}},
                 'startupProbe': {'httpGet': {'path': live, 'port': port}, 'periodSeconds': 5, 'failureThreshold': 60, 'timeoutSeconds': 2},
                 'livenessProbe': {'httpGet': {'path': live, 'port': port}, 'periodSeconds': 10, 'failureThreshold': 3, 'timeoutSeconds': 2},
                 'readinessProbe': {'httpGet': {'path': ready, 'port': port}, 'periodSeconds': 5, 'failureThreshold': 2, 'timeoutSeconds': 2}}
    if secret:
        container['envFrom'] = [{'secretRef': {'name': secret}}]
    if name == 'market':
        container['command'] = ['market-http']
    if schema:
        container['env'] = [{'name': 'SPRING_JPA_HIBERNATE_DDL_AUTO', 'value': 'create'}]
    spec = {'automountServiceAccountToken': False, 'nodeSelector': {'stockspoon.io/role': 'worker'},
            'imagePullSecrets': [{'name': 'ecr-pull'}], 'terminationGracePeriodSeconds': 45,
            'containers': [container], 'topologySpreadConstraints': [{'maxSkew': 1, 'topologyKey': 'kubernetes.io/hostname',
             'whenUnsatisfiable': 'DoNotSchedule', 'labelSelector': {'matchLabels': {'app': name}}}]}
    return {'apiVersion': 'apps/v1', 'kind': 'Deployment', 'metadata': metadata(name),
            'spec': {'replicas': 1 if schema else 2, 'selector': {'matchLabels': {'app': name}},
                     'strategy': {'type': 'RollingUpdate', 'rollingUpdate': {'maxUnavailable': 0, 'maxSurge': 1}},
                     'template': {'metadata': {'labels': {'app': name}}, 'spec': spec}}}


def service(name, port, node_port=None):
    spec = {'selector': {'app': name}, 'ports': [{'port': port, 'targetPort': port}]}
    if node_port:
        spec.update(type='NodePort', externalTrafficPolicy='Cluster')
        spec['ports'][0]['nodePort'] = node_port
    return {'apiVersion': 'v1', 'kind': 'Service', 'metadata': metadata(name), 'spec': spec}


def resources(config, credentials, schema=False):
    be, market = environment(config['data_ip'], credentials)
    result = [{'apiVersion': 'v1', 'kind': 'Namespace', 'metadata': {'name': NAMESPACE}}]
    for name, values in [('backend-env', be), ('market-env', market)]:
        result.append({'apiVersion': 'v1', 'kind': 'Secret', 'metadata': metadata(name), 'type': 'Opaque', 'stringData': values})
    if schema:
        result.append(deployment('backend-schema', config['backend'], 8080, '/actuator/health/liveness', '/actuator/health/readiness', 'backend-env', True))
        return result
    for name, image, port, live, ready, secret in [
        ('backend', config['backend'], 8080, '/actuator/health/liveness', '/actuator/health/readiness', 'backend-env'),
        ('market', config['market'], 8000, '/livez', '/readyz', 'market-env')]:
        result += [deployment(name, image, port, live, ready, secret), service(name, port)]
        result.append({'apiVersion': 'policy/v1', 'kind': 'PodDisruptionBudget', 'metadata': metadata(name),
                       'spec': {'minAvailable': 1, 'selector': {'matchLabels': {'app': name}}}})
    nginx = '''events {}\nhttp { access_log /dev/stdout; error_log /dev/stderr; server { listen 8080;\nlocation = /ping { return 200 'pong'; }\nlocation /api/ { proxy_pass http://backend:8080; proxy_set_header Host $host; proxy_set_header X-Forwarded-Proto https; }\nlocation /orderbooks/ { proxy_pass http://market:8000; proxy_http_version 1.1; proxy_set_header Connection ''; proxy_buffering off; proxy_read_timeout 3600s; }\n} }'''
    result.append({'apiVersion': 'v1', 'kind': 'ConfigMap', 'metadata': metadata('gateway'), 'data': {'nginx.conf': nginx}})
    gateway = deployment('gateway', config['gateway'], 8080, '/ping', '/ping')
    pod = gateway['spec']['template']['spec'];pod['volumes'] = [{'name': 'config', 'configMap': {'name': 'gateway'}}]
    pod['containers'][0]['volumeMounts'] = [{'name': 'config', 'mountPath': '/etc/nginx/nginx.conf', 'subPath': 'nginx.conf', 'readOnly': True}]
    result += [gateway, service('gateway', 8080, 32080)]
    return result
