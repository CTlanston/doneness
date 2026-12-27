'use strict';

// The input contains text and a dialect, never a module specifier to resolve.
function loadParser() {
  const acorn = process.getBuiltinModule('internal/deps/acorn/acorn/dist/acorn');
  const { stripTypeScriptTypes } = process.getBuiltinModule('node:module');
  const strip = text => stripTypeScriptTypes(text, { mode: 'strip' });
  const sample = 'const f = (x: number) => x + 1n;';
  const code = strip(sample);
  if (!process.permission || code.length !== sample.length ||
      acorn.parse(code, { ecmaVersion: 'latest' }).body.length !== 1) throw Error();
  return { acorn, strip };
}

// Flat preorder, no repeated locations, raw literal payloads or object metadata.
// RegExp and BigInt values never cross the protocol boundary.
function compact(tree) {
  const rows = [];
  function visit(node, parent, role, depth) {
    if (depth > 160 || rows.length >= 100000) throw RangeError();
    const id = rows.length;
    const value = node.name ?? (typeof node.value === 'string' ? node.value : '');
    const flags = (node.generator ? 1 : 0) | (node.computed ? 2 : 0) |
                  (node.directive !== undefined ? 4 : 0);
    rows.push([parent, role, node.type, node.start, node.end, value, flags, node.kind ?? '']);
    for (const [key, field] of Object.entries(node)) {
      if (Array.isArray(field)) {
        for (const child of field) if (child?.type) visit(child, id, key, depth + 1);
      } else if (field?.type) visit(field, id, key, depth + 1);
    }
  }
  visit(tree, -1, '', 0);
  return rows;
}

function parse({ id, lang, text }, { strip, acorn }) {
  try {
    const source = lang.endsWith('ts') ? strip(text) : text;
    if (source.length !== text.length) return { id, reason: 'offsets-shifted' };
    const comments = [];
    function read(sourceType) {
      comments.length = 0;
      return acorn.parse(source, {
        ecmaVersion: 'latest', sourceType, preserveParens: true,
        allowReturnOutsideFunction: sourceType === 'script',
        onComment(_block, _text, start, end) { comments.push([start, end]); }
      });
    }
    let tree;
    try {
      tree = read(lang.startsWith('c') ? 'script' : 'module');
    } catch (err) {
      if (!(err instanceof SyntaxError) || lang.length !== 2) throw err;
      tree = read('script');
    }
    return { id, rows: compact(tree), comments };
  } catch (err) {
    if (err.code === 'ERR_UNSUPPORTED_TYPESCRIPT_SYNTAX') return { id, reason: 'ts-not-erasable' };
    if (err instanceof RangeError) return { id, reason: 'tree-limit' };
    if (err instanceof SyntaxError || err.code === 'ERR_INVALID_TYPESCRIPT_SYNTAX') {
      const reason = text[err.pos] === '@' ? 'decorator' :
        text[err.pos] === '<' ? 'jsx' : 'invalid-syntax';
      return { id, reason };
    }
    return { id, reason: 'parser-failed' };
  }
}

let input = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', chunk => {
  input += chunk;
  if (input.length > 16 * 1024 * 1024) process.exit(2);
});
process.stdin.on('end', () => {
  const request = JSON.parse(input);
  if (request.v !== 1) process.exit(2);
  let parser;
  try { parser = loadParser(); } catch { process.exit(3); }
  const files = [];
  let bytes = 1024;
  for (const file of request.files) {
    const encoded = JSON.stringify(parse(file, parser));
    bytes += Buffer.byteLength(encoded) + 1;
    if (bytes > 64 * 1024 * 1024) process.exit(4);
    files.push(encoded);
  }
  process.stdout.write('{"v":1,"node":' + JSON.stringify(process.versions.node) +
                       ',"files":[' + files.join(',') + ']}');
});
