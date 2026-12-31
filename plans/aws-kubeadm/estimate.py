#!/usr/bin/env python3
"""Public Seoul on-demand price estimate; no AWS API calls or resource changes."""
import json
from decimal import Decimal as D
from pathlib import Path

HERE = Path(__file__).resolve().parent
prices = json.loads((HERE / 'pricing.json').read_text())


def rate(products, **attributes):
    matches = [p for p in products if all(p['product']['attributes'].get(k) == v for k, v in attributes.items())]
    if len(matches) != 1:
        raise ValueError(f'Expected one price product: {attributes}, got {len(matches)}')
    terms = list(matches[0]['terms']['OnDemand'].values())
    dimensions = [d for term in terms for d in term['priceDimensions'].values()]
    if len(dimensions) != 1:
        raise ValueError('Unexpected tiers; do not silently choose a price')
    return D(dimensions[0]['pricePerUnit']['USD'])


compute = prices['compute']['products']
other = {r['label']: r['products'] for r in prices['other']['results']}
units = {
    't4g.medium': rate(compute, instanceType='t4g.medium'),
    't4g.large': rate(compute, instanceType='t4g.large'),
    't4g.xlarge': rate(compute, instanceType='t4g.xlarge'),
    't3.medium': rate(compute, instanceType='t3.medium'),
    't3.large': rate(compute, instanceType='t3.large'),
    'gp3_GB_month': rate(other['gp3'], usagetype='APN2-EBS:VolumeUsage.gp3'),
    'nlb_hour': rate(other['nlb'], usagetype='APN2-LoadBalancerUsage'),
    'nlcu_hour': rate(other['nlb'], usagetype='APN2-LCUUsage'),
    'alb_hour': rate(other['alb'], usagetype='APN2-LoadBalancerUsage', locationType='AWS Region'),
    'alcu_hour': rate(other['alb'], usagetype='APN2-LCUUsage', locationType='AWS Region'),
    'ipv4_hour': rate(other['ipv4'], usagetype='APN2-PublicIPv4:InUseAddress'),
}


def estimate(worker='t4g.large', data_server=True, runtime=24, retention=None):
    """retention includes runtime and is the lifetime of EBS and both LBs."""
    hours = D(runtime)
    retained = D(runtime if retention is None else retention)
    if retained < hours or hours < 0:
        raise ValueError('retention must cover nonnegative runtime')
    servers = 6 + int(data_server)
    storage = 180 + (60 if data_server else 0)
    components = {
        'compute': (3 * units['t4g.medium'] + 3 * units[worker] + int(data_server) * units['t4g.large']) * hours,
        'EC2_public_IPv4': servers * units['ipv4_hour'] * hours,
        'ALB_public_IPv4_minimum_3': 3 * units['ipv4_hour'] * retained,
        'LB_hours': (units['nlb_hour'] + units['alb_hour']) * retained,
        'capacity_assumption_1_NLCU_and_1_ALCU': (units['nlcu_hour'] + units['alcu_hour']) * hours,
        'EBS_730h_month_approximation': D(storage) * units['gp3_GB_month'] * retained / 730,
    }
    total = sum(components.values())
    return {'worker_type': worker, 'data_server': data_server, 'EC2_count': servers,
            'runtime_hours': str(hours), 'retention_hours': str(retained),
            'gp3_GB': storage, 'components_USD': components, 'modeled_USD': total,
            'with_30_percent_planning_margin_USD': total * D('1.30')}


def render():
    return {
        'region': 'ap-northeast-2', 'currency': 'USD',
        'source': 'AWS Price List GetProducts, public Linux Shared OnDemand',
        'compute_queried_at': prices['compute']['queried_at'],
        'unit_rates': units,
        'recommended': [estimate(runtime=h) for h in [1, 8, 24, 40, 80, 730]],
        'cluster_only_24h_excludes_state_server': estimate(data_server=False),
        'worker_xlarge_24h': estimate(worker='t4g.xlarge'),
        '40h_running_with_7_day_retention': estimate(runtime=40, retention=168),
        'all_EC2_stopped_with_LB_and_volumes_retained_730h': estimate(runtime=0, retention=730),
        'EBS_only_retained_730h_USD': 240 * units['gp3_GB_month'],
        'exclusions': ['tax/FX', 'cross-AZ and internet transfer', 'S3/registry/snapshot storage and requests',
                       'CloudWatch/SSM/FIS optional billed features', 'DNS/domain',
                       'extra LB public IPs and capacity above assumed units',
                       'provisioned EBS IOPS/throughput beyond defaults'],
        'limits': 'A budget margin is not a guaranteed cap. EBS uses 730h/month planning approximation; actual billing is prorated. Standard CPU credits assumed; throttling must be observed.',
    }


if __name__ == '__main__':
    print(json.dumps(render(), default=str, indent=2))
