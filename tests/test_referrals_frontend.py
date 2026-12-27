"""Copy buttons on the referrals card must work without navigator.clipboard."""
from pathlib import Path
import subprocess


def test_referral_copy_works_on_plain_http_and_never_claims_a_failed_copy():
    path = Path(__file__).parents[1] / 'custom_components/power_sync/frontend/power-sync-referrals.js'
    script = r'''
    const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
    class Node {
      constructor(tag) { this.tag = tag; this.children = []; }
      append(e) { this.children.push(e); e.parent = this; }
      remove() { this.parent.children = this.parent.children.filter(x => x !== this); }
      replaceChildren() { this.children = []; }
      all() { return this.children.flatMap(x => [x, ...x.all()]); }
      focus() {}
      select() { selected = this.value; }
    }
    class Element { attachShadow() { return this.shadowRoot = new Node('shadow'); } }
    let selected, Card, allowed = true; const copied = [];
    const context = { HTMLElement: Element, navigator: {}, customElements: {get: () => undefined, define: (_, c) => { Card = c; }},
      document: {createElement: tag => new Node(tag), execCommand: () => { if (allowed) copied.push(selected); return allowed; }} };
    vm.createContext(context); vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), context);
    (async () => {
      const card = new Card();
      card._hass = {user: {is_admin: true}};
      card._summary = {code: 'CODE1', share_url: 'https://example.invalid/r/CODE1'};
      card.render();
      const click = label => card.shadowRoot.all().find(x => x.textContent === label).onclick();
      const shows = text => card.shadowRoot.all().some(x => x.textContent === text);
      await click('Copy code'); await click('Copy link');
      assert.deepEqual(copied, ['CODE1', 'https://example.invalid/r/CODE1']);
      assert.ok(shows('Copied.'));
      allowed = false; await click('Copy code');
      assert.ok(!shows('Copied.') && shows('Select and copy the code or link shown above.'));
      assert.ok(!card.shadowRoot.all().some(x => x.tag === 'textarea'), 'temporary field is removed');
    })().catch(e => { console.error(e); process.exit(1); });
    '''
    result = subprocess.run(['node', '-e', script, str(path)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
