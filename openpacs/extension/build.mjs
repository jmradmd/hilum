import { build } from 'esbuild';
import Ajv from 'ajv/dist/2020.js';
import standalone from 'ajv/dist/standalone/index.js';
import { fileURLToPath } from 'node:url';
import { readFileSync } from 'node:fs';

const started = performance.now();
const ajv = new Ajv({ code: { source: true }, strict: false, strictNumbers: true });
ajv.addFormat('uuid', /^[a-f\d]{8}-(?:[a-f\d]{4}-){3}[a-f\d]{12}$/i);
for (const name of ['common', 'hanging-protocol.v2', 'viewer-command']) {
  ajv.addSchema(
    JSON.parse(
      readFileSync(new URL('../../hilum/protocol/v1/' + name + '.schema.json', import.meta.url))
    )
  );
}
const validate = ajv.getSchema(
  'https://schemas.openpacs.example/hilum/v1/viewer-command.schema.json#/$defs/request'
);
await build({
  entryPoints: ['src/extension.tsx', 'src/mode.ts'],
  outdir: process.env.OUTDIR ?? '../viewer/dist',
  bundle: true,
  format: 'esm',
  platform: 'browser',
  publicPath: '/openpacs-ext/',
  assetNames: '[name]',
  target: 'es2022',
  minify: true,
  legalComments: 'eof',
  define: { 'process.env.NODE_ENV': '"production"' },
  loader: { '.css': 'text', '.wav': 'file' },
  plugins: [
    {
      name: 'frozen-command-schema',
      setup(builder) {
        builder.onResolve({ filter: /^\.\.\/\.\.\/apps\/shared\/clinical-strings$/ }, () => ({
          path: fileURLToPath(new URL('../../apps/shared/clinical-strings.ts', import.meta.url)),
        }));
        builder.onResolve({ filter: /^openpacs:validate$/ }, () => ({
          path: 'request',
          namespace: 'schema',
        }));
        builder.onLoad({ filter: /.*/, namespace: 'schema' }, () => ({
          contents: standalone(ajv, validate),
          resolveDir: process.cwd(),
        }));
      },
    },
  ],
});
console.log('Built viewer modules in ' + Math.round(performance.now() - started) + ' ms');
