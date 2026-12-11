"""A VPN image cannot qualify on base-image tests alone."""
import copy
import unittest
from test_platform_updates import load_cli
from platform_updates import UpdateError, verify_vpn_service_qualification


class VPNServiceEvidence(unittest.TestCase):
    def test_missing_failed_or_same_boot_evidence_is_rejected(self):
        checks = dict.fromkeys(('numeric_identity','file_access','openrc_service','state_copy'),True)
        first = {'tests':checks, 'production_data_used':False, 'boot_id':'11111111-1111-4111-8111-111111111111'}
        second = dict(first,boot_id='22222222-2222-4222-8222-222222222222')
        normal = {'service_replacement':first}
        candidate = {'inputs_sha512':'a'*128, 'boot_test':{'operation_id':'b'*24,
            'service_replacement':{'finalized':True,'clean_root':True,'production_data_used':False},
            'service_reboot_test':{'success':True,'operation_id':'b'*24,'inputs_sha512':'a'*128,'service_replacement':second}}}
        verify_vpn_service_qualification(candidate,normal)
        # An installed image built before the field was removed stays valid.
        old=copy.deepcopy(candidate);old['boot_test']['service_replacement']['invalid_groups_refused']=True
        verify_vpn_service_qualification(old,normal)
        for change in ('missing','failed','same-boot','wrong-input','missing-ownership','not-clean',
                       'old-evidence-false','old-evidence-not-clean'):
            value=copy.deepcopy(candidate)
            boot=value['boot_test']; reboot=boot['service_reboot_test']
            if change=='missing': del boot['service_replacement']
            elif change=='failed': reboot['success']=False
            elif change=='same-boot': reboot['service_replacement']['boot_id']=first['boot_id']
            elif change=='wrong-input': reboot['inputs_sha512']='c'*128
            elif change=='missing-ownership': del reboot['service_replacement']['tests']['file_access']
            elif change=='not-clean': boot['service_replacement']['clean_root']=False
            elif change=='old-evidence-false': boot['service_replacement']['invalid_groups_refused']=False
            else:
                boot['service_replacement']['invalid_groups_refused']=True
                del boot['service_replacement']['clean_root']
            with self.subTest(change=change),self.assertRaises(UpdateError):
                verify_vpn_service_qualification(value,normal)
