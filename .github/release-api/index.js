'use strict';
const fs = require('node:fs');
const path = require('node:path');
const {spawn} = require('node:child_process');

async function remaining(token) {
  if (!token || /\s/.test(token)) throw Error('Missing or invalid release credential');
  for (let attempt = 0; attempt < 3; attempt++) {
    const response = await fetch('https://api.github.com/rate_limit', {
      headers: {Authorization: 'Bearer ' + token, 'User-Agent': 'setup-php-release'},
      redirect: 'error', signal: AbortSignal.timeout(15000)
    });
    if (response.ok) {
      const quota = (await response.json()).resources.core.remaining;
      if (!Number.isInteger(quota) || quota < 0) throw Error('Invalid REST budget');
      return quota;
    }
    if (response.status < 500 || response.headers.has('retry-after')) break;
    await new Promise(resolve => setTimeout(resolve, 1000 * (attempt + 1)));
  }
  throw Error('Cannot check the release API budget');
}

async function select(primary, fallback, retry, check = remaining) {
  if (await check(primary)) {
    if (retry) throw Error('The original transfer failed with quota remaining');
    return primary;
  }
  if (!fallback || primary === fallback || !(await check(fallback))) {
    throw Error('No release API quota available');
  }
  console.log('::notice::The app REST budget is exhausted. Using the release fallback.');
  return fallback;
}

function safeRead(args) {
  if (args.some(x => /^(?:--hostname|--input|--method|-X|-f|-F|--field|--raw-field|--paginate|--include|-i|-H|--header)/.test(x))) return false;
  if (args[0] === 'api') return !args.includes('graphql') && args.some(x => /^(?:\/?repos\/|\/?rate_limit$)/.test(x));
  return ['release','run'].includes(args[0]) && ['list','view','download'].includes(args[1]);
}

function invoke(args, env) {
  return new Promise((resolve, reject) => {
    const p = spawn('gh', args, {env, stdio:['inherit','pipe','pipe']});
    let output = false;
    let diagnostic = '';
    p.stdout.on('data', () => { output = true; });
    p.stdout.pipe(process.stdout, {end:false});
    p.stderr.on('data', chunk => { diagnostic = (diagnostic + chunk).slice(-8192); });
    p.stderr.pipe(process.stderr, {end:false});
    p.on('error', reject);
    p.on('close', status => resolve({status: status ?? 1, diagnostic, output}));
  });
}

async function cli(args) {
  const env = {...process.env};
  const fallback = env.RELEASE_FALLBACK_PAT;
  delete env.RELEASE_FALLBACK_PAT;
  const key = Object.keys(env).find(k => k.toLowerCase() === 'path');
  env[key] = env[key].split(path.delimiter).filter(p => path.resolve(p) !== path.join(env.RUNNER_TEMP, 'setup-php-api-bin')).join(path.delimiter);
  const token = env.GH_TOKEN || env.GITHUB_TOKEN;
  if (fallback && token && token !== fallback && !safeRead(args) &&
      !args.some(a => a.startsWith('--hostname')) && (!env.GH_HOST || env.GH_HOST === 'github.com') &&
      ['api','release','run','workflow'].includes(args[0]) && !(await remaining(token))) {
    if (!(await remaining(fallback))) return 1;
    env.GH_TOKEN = fallback;
  }
  const result = await invoke(args, env);
  // Never replay a mutation, a partial response, or secondary throttling.
  if (!result.status || !token || !fallback || fallback === token || result.output ||
      !safeRead(args) || !/API rate limit exceeded/i.test(result.diagnostic) ||
      /secondary|retry-after|abuse/i.test(result.diagnostic) || (env.GH_HOST && env.GH_HOST !== 'github.com')) return result.status;
  if (await remaining(token) || !(await remaining(fallback))) return result.status;
  return (await invoke(args, {...env, GH_TOKEN:fallback})).status;
}

async function main() {
  const env = process.env;
  if (process.argv[2] === '--gh') {
    process.exitCode = await cli(process.argv.slice(3));
    return;
  }
  const token = await select(env.INPUT_PRIMARY, env.INPUT_FALLBACK, env.INPUT_RETRY === 'true');
  console.log('::add-mask::' + token);
  fs.appendFileSync(env.GITHUB_OUTPUT, 'token=' + token + '\n');
  if (process.platform === 'win32') return;
  const dir = path.join(env.RUNNER_TEMP, 'setup-php-api-bin');
  fs.mkdirSync(dir, {recursive:true});
  const quote = value => "'" + value.replaceAll("'", "'\\''") + "'";
  const script = '#!/bin/sh\nexec ' + quote(process.execPath) + ' ' + quote(__filename) + ' --gh "$@"\n';
  fs.writeFileSync(path.join(dir, 'gh'), script, {mode:0o755});
  fs.appendFileSync(env.GITHUB_PATH, dir + '\n');
}

module.exports = {select,safeRead};
if (require.main === module) main().catch(() => {
  console.error('::error::Release API operation failed. Verify the original error and quota before retrying.');
  process.exitCode = 1;
});
