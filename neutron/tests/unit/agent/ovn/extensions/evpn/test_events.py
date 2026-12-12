#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

from unittest import mock

from neutron.agent.ovn.extensions.evpn import events
from neutron.agent.ovn.extensions.evpn import fsm
from neutron.common.ovn import constants as ovn_const
from neutron.services.evpn import constants as svc_const
from neutron.tests import base
from neutron.tests.unit import fake_resources

CHASSIS = 'this-chassis'
OTHER_CHASSIS = 'other-chassis'
VRF = 'vr0a1b2c3d-fff'
MAC = 'aa:bb:cc:dd:ee:ff'


class TestPortBindingMove(base.BaseTestCase):
    """The EVPN port moves between the members of its HA chassis group.

    OVN keeps the VRF on all of them, so no VRF event follows the move.
    """

    def setUp(self):
        super().setUp()
        self.executor = mock.Mock()
        self.fsm = fsm.EvpnFSM()
        with mock.patch.object(fsm.evpn_executor, 'EvpnExecutor',
                               return_value=self.executor):
            self.fsm.setup(mock.Mock(), mock.Mock(br_mtu=1500), mock.Mock())
        self.events = [
            events.PortBindingLrpEvpnCreateEvent(self.fsm, CHASSIS),
            events.PortBindingLrpEvpnDeleteEvent(self.fsm, CHASSIS)]

    def _row(self, chassis, evpn=True):
        external_ids = {svc_const.EVPN_LRP_VNI_EXT_ID_KEY: '10',
                        svc_const.EVPN_LRP_VLAN_EXT_ID_KEY: '1'}
        return fake_resources.FakeOvsdbRow.create_one_ovsdb_row(attrs={
            'logical_port': 'cr-evpn-lrp',
            'mac': [MAC],
            'chassis': self._refs(chassis),
            'options': {ovn_const.LR_OPTIONS_DR_VRF_NAME: VRF},
            'external_ids': external_ids if evpn else {}})

    @staticmethod
    def _refs(chassis):
        refs = []
        for name in chassis:
            ref = mock.Mock()
            ref.name = name
            refs.append(ref)
        return refs

    def _update(self, new, old, evpn=True):
        """Deliver a Port_Binding update, as the IDL would."""
        row = self._row(new, evpn=evpn)
        old_row = mock.Mock(spec_set=['chassis'])
        old_row.chassis = self._refs(old)
        matched = [event for event in self.events
                   if event.ROW_UPDATE in event.events and
                   event.match_fn(event.ROW_UPDATE, row, old_row)]
        for event in matched:
            event.run(event.ROW_UPDATE, row, old_row)
        return matched

    def _advertise(self):
        self.fsm.advance(fsm.EVPNEvent.VRF_CREATE, VRF)
        self._update([CHASSIS], [])
        self.assertEqual(fsm.EVPNState.ADVERTISING,
                         self.fsm.instances[VRF].state)

    def _assert_released(self):
        self.assertEqual(fsm.EVPNState.WAITING_FOR_PORT_BINDING,
                         self.fsm.instances[VRF].state)
        self.executor.deprovision.assert_called_once_with(
            self.fsm.instances[VRF])

    def test_port_moves_to_another_chassis(self):
        self._advertise()
        self._update([OTHER_CHASSIS], [CHASSIS])
        self._assert_released()

    def test_port_is_unbound_before_it_moves(self):
        self._advertise()
        self._update([], [CHASSIS])
        self._assert_released()
        self._update([OTHER_CHASSIS], [])
        self._assert_released()

    def test_port_moves_and_old_chassis_is_deleted(self):
        # A reference to a deleted Chassis row resolves to an empty list.
        self._advertise()
        self._update([OTHER_CHASSIS], [])
        self._assert_released()

    def test_port_moves_back(self):
        self._advertise()
        self._update([OTHER_CHASSIS], [CHASSIS])
        self._update([CHASSIS], [OTHER_CHASSIS])
        self.assertEqual(fsm.EVPNState.ADVERTISING,
                         self.fsm.instances[VRF].state)
        self.assertEqual(2, self.executor.provision.call_count)

    def test_port_moves_after_vrf_is_deleted(self):
        # ovn-controller exits: it deletes the VRF and unbinds the port, and
        # creates the VRF again as a standby member when it is back.
        self._advertise()
        self.fsm.advance(fsm.EVPNEvent.VRF_DELETE, VRF)
        self._update([OTHER_CHASSIS], [])
        self.assertNotIn(VRF, self.fsm.instances)
        self.fsm.advance(fsm.EVPNEvent.VRF_CREATE, VRF)
        self.assertEqual(fsm.EVPNState.WAITING_FOR_PORT_BINDING,
                         self.fsm.instances[VRF].state)
        self.executor.provision.assert_called_once()

    def test_port_moves_between_other_chassis(self):
        self.fsm.advance(fsm.EVPNEvent.VRF_CREATE, VRF)
        self._update(['third-chassis'], [OTHER_CHASSIS])
        self.assertEqual(fsm.EVPNState.WAITING_FOR_PORT_BINDING,
                         self.fsm.instances[VRF].state)
        self.executor.deprovision.assert_not_called()

    def test_port_of_an_unknown_vrf_moves(self):
        self._update(['third-chassis'], [OTHER_CHASSIS])
        self.assertEqual({}, self.fsm.instances)

    def test_other_ports_are_ignored(self):
        self.assertEqual(
            [], self._update([OTHER_CHASSIS], [CHASSIS], evpn=False))

    def test_update_without_chassis_change_is_ignored(self):
        row = self._row([OTHER_CHASSIS])
        old = mock.Mock(spec_set=['options'])
        for event in self.events:
            self.assertFalse(event.match_fn(event.ROW_UPDATE, row, old))
