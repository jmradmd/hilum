import { readFileSync } from 'node:fs';
import Ajv from 'ajv/dist/2020.js';

// Use the same frozen request contract as the browser's openpacs:validate module.
const ajv = new Ajv({ strict: false, strictNumbers: true });
ajv.addFormat('uuid', /^[a-f\d]{8}-(?:[a-f\d]{4}-){3}[a-f\d]{12}$/i);
for (const name of ['common', 'hanging-protocol.v2', 'viewer-command']) {
  const url = new URL(`../../../hilum/protocol/v1/${name}.schema.json`, import.meta.url);
  ajv.addSchema(JSON.parse(readFileSync(url, 'utf8')));
}
export default ajv.getSchema(
  'https://schemas.openpacs.example/hilum/v1/viewer-command.schema.json#/$defs/request',
);
