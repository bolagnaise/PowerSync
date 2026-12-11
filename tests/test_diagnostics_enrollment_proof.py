"""A support sign-up needs a reply that only this installation's key can sign."""
import asyncio
import base64
import copy
import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = '_enrollment_proof_test'
package = ModuleType(PACKAGE)
package.__path__ = [str(ROOT / 'custom_components/power_sync/diagnostics_access')]
sys.modules[PACKAGE] = package
spec = importlib.util.spec_from_file_location(PACKAGE + '.runtime', Path(package.__path__[0]) / 'runtime.py')
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
wire = module.wire

REQUEST = 'c' * 64
TICKET = '123456789012345678'


class Store:
    def __init__(self):
        self.value = None

    async def async_load(self):
        return copy.deepcopy(self.value)

    async def async_save(self, value):
        self.value = copy.deepcopy(value)


def code(value):
    return 'pse1.' + wire.b64(json.dumps(value).encode())


def test_reply_is_signed_by_the_installation_and_bound_to_the_ticket():
    async def run():
        runtime = module.AccessRuntime(None, Store(), None, None)
        with pytest.raises(wire.WireError, match='enrollment_code_invalid'):
            await runtime.prove_enrollment(code({'request_id': REQUEST, 'ticket': TICKET}))
        identity = await runtime.setup_identity()
        result = await runtime.prove_enrollment(code({'request_id': REQUEST, 'ticket': TICKET}))
        assert result['ticket'] == TICKET and result['reply'].startswith('psp1.')
        packet = json.loads(wire.unb64(result['reply'][5:]))
        payload = wire.verify(packet, identity['public_key'], 'enrollment', identity['root'], REQUEST)
        assert payload == {'type': 'enrollment_proof', 'request_id': REQUEST, 'ticket': TICKET}
        # The reply cannot pass as any other signed message.
        for purpose in ('installation', 'client', 'boot', 'runner', 'authority'):
            with pytest.raises(wire.WireError):
                wire.verify(packet, identity['public_key'], purpose, identity['root'], REQUEST)
        # Another installation's key does not verify it.
        _, other = wire.keypair()
        with pytest.raises(wire.WireError):
            wire.verify(packet, other, 'enrollment', identity['root'], REQUEST)
        # Signing stores nothing and grants nothing.
        assert runtime.grants == {} and runtime.reviews == {}
        for bad in ('', 'psa1.' + 'x' * 10, 'pse1.!!', code({'request_id': REQUEST}),
                    code({'request_id': 'C' * 64, 'ticket': TICKET}), code({'request_id': REQUEST, 'ticket': '12'}),
                    code({'request_id': REQUEST, 'ticket': TICKET, 'extra': 1}), None, 5):
            with pytest.raises(wire.WireError, match='enrollment_code_invalid'):
                await runtime.prove_enrollment(bad)
        runtime.root_pending = True
        with pytest.raises(wire.WireError, match='revocation_pending'):
            await runtime.prove_enrollment(code({'request_id': REQUEST, 'ticket': TICKET}))
    asyncio.run(run())


def test_admin_api_exposes_the_signing_action_and_its_safe_reason():
    source = (ROOT / 'custom_components/power_sync/diagnostics_access/ha.py').read_text()
    assert 'action == "enrollment_proof"' in source and '"enrollment_code_invalid"' in source
