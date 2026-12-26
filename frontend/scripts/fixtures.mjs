import { readFileSync, writeFileSync } from 'node:fs';
const source = readFileSync(new URL('../../开发与协作指南.md', import.meta.url), 'utf8').replaceAll('\r', '');
const fixtures = {};
for (const section of source.split(/^#### /m).slice(1)) {
  const key = section.match(/^`([A-Z]+) \/api\/v1\/(.*?)`/);
  const sample = section.match(/返回的 `data`\n\n```json\n([\s\S]+?)\n```/);
  if (key && sample) fixtures[key[1] + ' /' + key[2]] = JSON.parse(sample[1]);
}
if (Object.keys(fixtures).length !== 27) throw new Error('接口契约数与 v1.2 不符');
writeFileSync(new URL('../src/mocks/v12.json', import.meta.url), JSON.stringify(fixtures, null, 2) + '\n');
