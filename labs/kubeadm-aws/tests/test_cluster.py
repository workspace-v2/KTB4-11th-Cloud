import importlib.util
import tempfile
from pathlib import Path
import unittest

path = Path(__file__).resolve().parents[1]/'scripts/cluster.py'
spec = importlib.util.spec_from_file_location('cluster', path)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class ClusterContracts(unittest.TestCase):
    def setUp(self):
        self.bundle = {'endpoint':'lab-abcd.elb.ap-northeast-2.amazonaws.com:6443','token':'abcdef.0123456789abcdef','ca_hash':'sha256:'+'a'*64}

    def test_worker_discovery_is_pinned_without_cp_key(self):
        cfg=m.join_configuration(self.bundle,'stockspoon-lab25-worker-1','10.240.1.20','worker')
        self.assertNotIn('controlPlane',cfg)
        self.assertEqual(cfg['discovery']['bootstrapToken']['caCertHashes'],['sha256:'+'a'*64])

    def test_control_plane_joins_own_advertise_address(self):
        cfg=m.join_configuration(dict(self.bundle,certificate_key='b'*64),'stockspoon-lab25-cp-2','10.240.2.20','control')
        self.assertEqual(cfg['controlPlane']['localAPIEndpoint']['advertiseAddress'],'10.240.2.20')

    def test_rejects_unpinned_ca_or_cp_key_to_worker(self):
        for b in [dict(self.bundle,ca_hash=''),dict(self.bundle,certificate_key='b'*64)]:
            with self.assertRaises(ValueError):m.join_configuration(b,'stockspoon-lab25-worker-1','10.240.1.20','worker')

    def test_rejects_nonlab_name_and_missing_cp_key(self):
        for name,role in [('production-cp','control'),('stockspoon-lab25-cp-2','control')]:
            with self.assertRaises(ValueError):m.join_configuration(self.bundle,name,'10.240.1.20',role)

    def test_ha_init_endpoint_and_runtime(self):
        cfg=m.init_configuration('stockspoon-lab25-cp-1','10.240.1.20',self.bundle['endpoint'],self.bundle['token'],'b'*64)
        self.assertEqual(cfg[1]['controlPlaneEndpoint'],self.bundle['endpoint'])
        self.assertEqual(cfg[2]['cgroupDriver'],'systemd')

    def test_private_file_never_overwrites(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'bundle';m.write_private(p,'synthetic')
            self.assertEqual(p.stat().st_mode&0o777,0o600)
            with self.assertRaises(FileExistsError):m.write_private(p,'replacement')


if __name__ == '__main__':unittest.main()
