// Run the same inline renderer the dashboard uses, without a browser dependency.
const fs = require('node:fs');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const html = fs.readFileSync(require('node:path').join(__dirname, '..', 'dashboard.html'), 'utf8');
const elements = {};
const context = {document: {getElementById: id => elements[id] ??= {style: {}}}};
const renderer = html.match(/function renderVram\(gpu\) \{[\s\S]*?\n\}/);
assert.ok(renderer);
vm.runInNewContext(renderer[0], context);
for (const [gpu, used, percent, arc] of [
  [{usedMB:4096,totalMB:8192}, '4,0', '50%', '50 100'],
  [{usedMB:0,totalMB:8192}, '0,0', '0%', '0 100'],
  [{usedMB:8192,totalMB:8192}, '8,0', '100%', '100 100'],
  [null, '—', '—', '0 100'],
  [{usedMB:0,totalMB:0}, '—', '—', '0 100'],
  [{usedMB:9,totalMB:8}, '—', '—', '0 100'],
  [{usedMB:NaN,totalMB:8}, '—', '—', '0 100']
]) {
  context.renderVram(gpu);
  assert.equal(elements.vramUsed.textContent, used);
  assert.equal(elements.vramPercent.textContent, percent);
  assert.equal(elements.vramArc.style.strokeDasharray, arc);
}
console.log('VRAM: 7/7');
