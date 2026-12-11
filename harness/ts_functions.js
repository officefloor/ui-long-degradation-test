// TypeScript/TSX and Svelte function extraction for harness/tsparse.py — a long-lived worker.
//
// WHY: lizard's TypeScript reader (1.23.0 and 1.24.1 alike) silently drops functions (see tsparse.py and
// parser_selftest.py). This uses the TypeScript compiler's own parser instead, pinned in
// tools/package.json, and reports functions in lizard's shape so every caller is unchanged.
//
// Protocol: one JSON request per stdin line {"path": str, "code": str}; one JSON response per
// stdout line {"functions": [...]} or {"error": str}.
//
// Model (matches lizard's, minus its tokeniser faults):
//   * every function-like node with a body is a function — declarations, methods, accessors,
//     constructors, arrow functions and function expressions. A callback is its OWN function;
//     its complexity and lines are not added to the function that encloses it.
//   * CC = 1 + if (else-if is its own if) + for/for-in/for-of + while + do-while + catch + case
//     + ?: + && + || + ??. lizard's set, except `??`, which lizard tokenises as two `?` and so
//     counts twice; it is one short-circuit, like `||`, and counts once here.
//   * nloc = lines holding at least one token owned by the function (comments and blank lines
//     excluded; a token inside a nested function belongs to the nested function).
//   * name: the declared name; for an arrow/function expression, the variable, property or
//     class field it initialises — directly or as the argument of a plain-identifier call that
//     does (`x = computed(() => …)` is `x`; `xs = list.map(…)`'s callback is not) — else
//     `(anonymous)`. Lines a callback shares with its encloser (`});`) count for both, so an
//     enclosing function's nloc can read one or two above lizard's. long_name is lizard's
//     `name ( a , b )` (an anonymous function's long_name is `(anonymous)`, as in lizard).
'use strict';
const path = require('path');
const readline = require('readline');

const ts = require(process.env.TS_MODULE ||
  path.join(__dirname, '..', 'tools', 'node_modules', 'typescript'));
const K = ts.SyntaxKind;

const FN = new Set([K.FunctionDeclaration, K.MethodDeclaration, K.ArrowFunction, K.FunctionExpression,
  K.Constructor, K.GetAccessor, K.SetAccessor]);
const DECISION = new Set([K.IfStatement, K.ConditionalExpression, K.CaseClause, K.ForStatement,
  K.ForInStatement, K.ForOfStatement, K.WhileStatement, K.DoStatement, K.CatchClause]);
const SHORT_CIRCUIT = new Set([K.AmpersandAmpersandToken, K.BarBarToken, K.QuestionQuestionToken]);
const NAMED_HOLDER = new Set([K.VariableDeclaration, K.PropertyDeclaration, K.PropertyAssignment]);

function propName(n) {
  if (!n) return null;
  if (ts.isIdentifier(n) || ts.isPrivateIdentifier(n) || ts.isStringLiteral(n) || ts.isNumericLiteral(n)) {
    return n.text;
  }
  return n.getText();
}

function fnName(n) {
  if (n.kind === K.Constructor) return 'constructor';
  if (n.name) return propName(n.name);
  // Anonymous: take the name of what it initialises, looking through one wrapping call.
  let holder = n.parent;
  if (holder && ts.isParenthesizedExpression(holder)) holder = holder.parent;
  // Only a plain-identifier wrapper (`computed(…)`, `effect(…)`, `input(…)`): a callback passed
  // to a method (`xs.map(…)`) is not the thing the variable names, and stays anonymous.
  if (holder && ts.isCallExpression(holder) && ts.isIdentifier(holder.expression) &&
      holder.arguments.includes(n)) holder = holder.parent;
  if (holder && NAMED_HOLDER.has(holder.kind) && holder.name) return propName(holder.name);
  if (holder && ts.isBinaryExpression(holder) && holder.operatorToken.kind === K.EqualsToken) {
    const l = holder.left;
    if (ts.isIdentifier(l)) return l.text;
    if (ts.isPropertyAccessExpression(l)) return l.name.text;
  }
  return '(anonymous)';
}

function paramNames(n) {
  return n.parameters.map((p) => (ts.isIdentifier(p.name) ? p.name.text : p.name.getText()));
}

// Declarations that are the module's, not the component's, when a Svelte instance script's top level
// is read as the component's body (see analyseSvelte): a TSX file has these outside its component.
const MODULE_LEVEL = new Set([K.ImportDeclaration, K.InterfaceDeclaration, K.TypeAliasDeclaration]);

// The functions of one parsed source, as records {node, cc, lines}. With `root` (a record of the
// caller's), tokens at the source's top level belong to `root` instead of to no function, except
// MODULE_LEVEL statements.
function collect(sf, root) {
  const line = (pos) => sf.getLineAndCharacterOfPosition(pos).line + 1;
  const out = [];

  // The innermost function owning each token -> its line set.
  const visit = (node, owner) => {
    let me = owner;
    if (FN.has(node.kind) && node.body) {
      me = { node, cc: 1, lines: new Set() };
      out.push(me);
    } else if (me) {
      if (DECISION.has(node.kind)) me.cc++;
      if (ts.isBinaryExpression(node) && SHORT_CIRCUIT.has(node.operatorToken.kind)) me.cc++;
    }
    const kids = node.getChildren(sf);
    if (kids.length === 0) {
      // A leaf token: every line it spans is a code line of its owner (template strings span lines).
      if (me && node.kind !== K.EndOfFileToken) {
        const a = line(node.getStart(sf)), b = line(node.getEnd());
        for (let i = a; i <= b; i++) me.lines.add(i);
      }
      return;
    }
    for (const k of kids) {
      if (k.kind >= K.FirstJSDocNode && k.kind <= K.LastJSDocNode) continue; // a comment, not code
      if (k.kind === K.JsxText && k.containsOnlyTriviaWhiteSpaces) continue;
      visit(k, me === root && k.parent === sf && MODULE_LEVEL.has(k.kind) ? null : me);
    }
  };
  visit(sf, root || null);
  return out;
}

// A record from `collect` in lizard's shape.
function tsShape(sf, { node, cc, lines }) {
  const line = (pos) => sf.getLineAndCharacterOfPosition(pos).line + 1;
  const name = fnName(node);
  return {
    name,
    long_name: name === '(anonymous)' ? name : `${name} ( ${paramNames(node).join(' , ')} )`.replace('(  )', '( )'),
    cyclomatic_complexity: cc,
    nloc: lines.size,
    start_line: line(node.getStart(sf)),
    end_line: line(node.getEnd()),
  };
}

const byPosition = (a, b) => a.start_line - b.start_line || a.end_line - b.end_line;

function analyse(file, code) {
  if (/\.svelte$/i.test(file)) return analyseSvelte(file, code);
  const kind = /\.tsx$/i.test(file) ? ts.ScriptKind.TSX : ts.ScriptKind.TS;
  const sf = ts.createSourceFile(file, code, ts.ScriptTarget.Latest, true, kind);
  return collect(sf, null).map((r) => tsShape(sf, r)).sort(byPosition);
}

// ── Svelte components ──────────────────────────────────────────────────────────────────────────
// A .svelte file is read in the model above, so that a Svelte component measures as the same
// component written in TSX would:
//   * the COMPONENT is one function, named after the file (`PersonRow.svelte` -> `PersonRow`). It
//     owns what a TSX component function owns: the instance script's top level (it runs when the
//     component is created; imports, interfaces and type aliases excepted, which TSX holds at module
//     level) and the template (what TSX returns as JSX).
//   * functions in the scripts are read by the TypeScript compiler, exactly as in a .ts file: each
//     script is parsed on its own with everything else in the file blanked, so offsets and lines
//     are the file's. `<script module>` is module level: its top level belongs to no function.
//   * the template is read from the Svelte compiler's own parse. Its decisions count toward the
//     function that encloses them: {#if} and each {:else if} +1, {#each} +1 (a loop, as a `for`;
//     TSX's `.map(cb)` instead makes `cb` its own function, so a list costs the TSX component 0 and
//     its callback 1), {#await} +1 and its {:catch} +1, and inside template expressions the same
//     set as above (?:, &&, ||, ??, and the statements of any function body). A function in a
//     template expression (`onclick={() => …}`) is its own function, anonymous as in TSX unless a
//     {@const} or object property names it; a {#snippet name(args)} is its own function.
//   * nloc: lines holding a non-blank character the function owns. In the template a character
//     belongs to the innermost function whose source range holds it; HTML comments belong to none.
//     (A /* comment */ inside a template expression is counted as code; it is rare.)
//   * <style> is not code here, as a .css file is not.
// Loaded on first use, so a stack with no .svelte file does not need it installed.
let svelte = null;
const svelteCompiler = () => svelte || (svelte = require(process.env.SVELTE_MODULE ||
  path.join(__dirname, '..', 'tools', 'node_modules', 'svelte', 'compiler')));

const ES_FN = new Set(['ArrowFunctionExpression', 'FunctionExpression', 'FunctionDeclaration']);
const ES_DECISION = new Set(['IfStatement', 'ConditionalExpression', 'ForStatement', 'ForInStatement',
  'ForOfStatement', 'WhileStatement', 'DoWhileStatement', 'CatchClause']);
const ES_SHORT_CIRCUIT = new Set(['&&', '||', '??']);
const NOT_CHILDREN = new Set(['type', 'start', 'end', 'loc', 'name_loc', 'metadata', 'parent', 'raw', 'data']);

function blankExcept(code, start, end) {
  const out = new Array(code.length);
  for (let i = 0; i < code.length; i++) {
    const c = code[i];
    out[i] = (i >= start && i < end) || c === '\n' || c === '\r' ? c : ' ';
  }
  return out.join('');
}

function lineIndex(code) {
  const starts = [0];
  for (let i = 0; i < code.length; i++) if (code[i] === '\n') starts.push(i + 1);
  return (pos) => {
    let lo = 0, hi = starts.length - 1;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if (starts[mid] <= pos) lo = mid; else hi = mid - 1;
    }
    return lo + 1;
  };
}

function esKeyName(k) {
  if (!k) return null;
  if (k.type === 'Identifier') return k.name;
  if (k.type === 'Literal') return String(k.value);
  return null;
}

// The ESTree twin of fnName: the declared name, else what the function initialises.
function esFnName(node, parent, grand) {
  if (node.id && node.id.name) return node.id.name;
  let holder = parent, outer = grand;
  if (holder && holder.type === 'CallExpression' && holder.callee.type === 'Identifier' &&
      holder.arguments.includes(node)) { holder = grand; outer = null; }
  if (!holder) return '(anonymous)';
  if (holder.type === 'VariableDeclarator' && holder.id.type === 'Identifier') return holder.id.name;
  if ((holder.type === 'Property' || holder.type === 'PropertyDefinition') && !holder.computed) {
    return esKeyName(holder.key) || '(anonymous)';
  }
  if (holder.type === 'AssignmentExpression' && holder.operator === '=') {
    if (holder.left.type === 'Identifier') return holder.left.name;
    if (holder.left.type === 'MemberExpression' && !holder.left.computed) return esKeyName(holder.left.property) || '(anonymous)';
  }
  return '(anonymous)';
}

function esParamNames(params, code) {
  return (params || []).map((p) => {
    if (p.type === 'Identifier') return p.name;
    if (p.type === 'AssignmentPattern' && p.left.type === 'Identifier') return p.left.name;
    return code.slice(p.start, p.end).replace(/\s+/g, ' ');
  });
}

function analyseSvelte(file, code) {
  const ast = svelteCompiler().parse(code, { modern: true });
  const lineOf = lineIndex(code);
  const base = path.basename(file).replace(/\.svelte$/i, '');
  const component = { name: base, params: [], cc: 1, lines: new Set(), node: null };
  const out = [];

  // Scripts, through the TypeScript compiler.
  for (const [script, root] of [[ast.instance, component], [ast.module, null]]) {
    if (!script || !script.content) continue;
    const { start, end } = script.content;
    const sf = ts.createSourceFile(file + '.ts', blankExcept(code, start, end), ts.ScriptTarget.Latest,
      true, ts.ScriptKind.TS);
    for (const r of collect(sf, root)) out.push(tsShape(sf, r));
  }

  // The template, from the Svelte AST.
  const own = new Array(code.length).fill(undefined);
  const claim = (start, end, rec) => { for (let i = start; i < end; i++) own[i] = rec; };
  const template = [];

  const walk = (node, owner, parent, grand) => {
    if (!node || typeof node !== 'object') return;
    if (Array.isArray(node)) { for (const n of node) walk(n, owner, parent, grand); return; }
    if (typeof node.type !== 'string') return;
    let me = owner;
    switch (node.type) {
      case 'Comment':
        claim(node.start, node.end, null);
        return;
      case 'SnippetBlock':
        me = { name: node.expression && node.expression.name || '(anonymous)',
               params: esParamNames(node.parameters, code), cc: 1, lines: new Set(), start: node.start, end: node.end };
        template.push(me);
        claim(node.start, node.end, me);
        break;
      case 'IfBlock':
      case 'EachBlock':
        me.cc++;
        break;
      case 'AwaitBlock':
        me.cc += node.catch ? 2 : 1;
        break;
      case 'SwitchCase':
        if (node.test) me.cc++;
        break;
      case 'LogicalExpression':
        if (ES_SHORT_CIRCUIT.has(node.operator)) me.cc++;
        break;
      default:
        if (ES_FN.has(node.type) && node.body) {
          me = { name: esFnName(node, parent, grand), params: esParamNames(node.params, code), cc: 1,
                 lines: new Set(), start: node.start, end: node.end };
          template.push(me);
          claim(node.start, node.end, me);
        } else if (ES_DECISION.has(node.type)) {
          me.cc++;
        }
    }
    for (const key of Object.keys(node)) {
      if (NOT_CHILDREN.has(key)) continue;
      walk(node[key], me, node, parent);
    }
  };
  const top = (ast.fragment && ast.fragment.nodes) || [];
  for (const n of top) claim(n.start, n.end, component);
  for (const n of top) walk(n, component, ast.fragment, null);
  for (const n of top) {
    for (let i = n.start; i < n.end; i++) {
      const rec = own[i];
      if (rec && !/\s/.test(code[i])) rec.lines.add(lineOf(i));
    }
  }

  const shape = (r, startLine, endLine) => ({
    name: r.name,
    long_name: r.name === '(anonymous)' ? r.name : `${r.name} ( ${r.params.join(' , ')} )`.replace('(  )', '( )'),
    cyclomatic_complexity: r.cc,
    nloc: r.lines.size,
    start_line: startLine,
    end_line: endLine,
  });
  for (const r of template) out.push(shape(r, lineOf(r.start), lineOf(r.end)));
  if (component.lines.size) {
    const ls = [...component.lines];
    out.push(shape(component, Math.min(...ls), Math.max(...ls)));
  }
  return out.sort(byPosition);
}

if (require.main === module) {
  if (process.argv[2] === '--version') {
    process.stdout.write(ts.version + '\n');
  } else if (process.argv[2] === '--svelte-version') {
    process.stdout.write(svelteCompiler().VERSION + '\n');
  } else {
    const rl = readline.createInterface({ input: process.stdin, terminal: false });
    rl.on('line', (l) => {
      let res;
      try {
        const req = JSON.parse(l);
        res = { functions: analyse(req.path, req.code) };
      } catch (e) {
        res = { error: String(e && e.stack || e) };
      }
      process.stdout.write(JSON.stringify(res) + '\n');
    });
  }
}

module.exports = { analyse };
