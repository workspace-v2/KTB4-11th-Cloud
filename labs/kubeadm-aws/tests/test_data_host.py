import copy
import importlib.util
from pathlib import Path
import unittest
p=Path(__file__).resolve().parents[1]/'scripts/data_host.py';s=importlib.util.spec_from_file_location('data_host',p);m=importlib.util.module_from_spec(s);s.loader.exec_module(m)
class DiskGuard(unittest.TestCase):
 def test_root_used_and_wrong_volumes_rejected(self):
  disk={'path':'/dev/nvme1n1','serial':'vol0123ab','size':40*1024**3,'type':'disk','fstype':None,'mountpoints':[None]}
  self.assertEqual(m.select_new_disk([disk],'vol-0123ab'),'/dev/nvme1n1')
  for patch in [{'children':[{}]},{'fstype':'ext4'},{'mountpoints':['/']},{'size':20*1024**3},{'serial':'vol1111'}]:
   with self.assertRaises(ValueError):m.select_new_disk([dict(disk,**patch)],'vol-0123ab')
if __name__=='__main__':unittest.main()
