'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {select,safeRead} = require('./index');

test('app first, fallback only on confirmed exhaustion', async () => {
  assert.equal(await select('app','secondary',false,async () => 1), 'app');
  assert.equal(await select('app','secondary',false,async t => t === 'app' ? 0 : 1), 'secondary');
  await assert.rejects(select('app','secondary',false,async () => 0));
  await assert.rejects(select('app','secondary',true,async () => 1));
  await assert.rejects(select('app','secondary',false,async () => {throw Error('403');}));
  await assert.rejects(select('secondary','secondary',true,async () => 0));
});

test('do not replay writes, partial pagination or credentials with an alternate host', () => {
  assert.ok(safeRead(['api','repos/owner/repo']));
  assert.ok(safeRead(['release','view','tag']));
  for (const args of [['release','upload'],['api','repos/x','--method','POST'],['api','repos/x','--input','-'],
    ['api','repos/x','--hostname=example.com'],['api','repos/x','--paginate'],['api','graphql']]) {
    assert.ok(!safeRead(args));
  }
});
