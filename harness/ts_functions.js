// TypeScript/TSX function extraction for harness/tsparse.py — a long-lived worker.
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

function analyse(file, code) {
  const kind = /\.tsx$/i.test(file) ? ts.ScriptKind.TSX : ts.ScriptKind.TS;
  const sf = ts.createSourceFile(file, code, ts.ScriptTarget.Latest, true, kind);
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
      visit(k, me);
    }
  };
  visit(sf, null);

  return out.map(({ node, cc, lines }) => {
    const name = fnName(node);
    return {
      name,
      long_name: name === '(anonymous)' ? name : `${name} ( ${paramNames(node).join(' , ')} )`.replace('(  )', '( )'),
      cyclomatic_complexity: cc,
      nloc: lines.size,
      start_line: line(node.getStart(sf)),
      end_line: line(node.getEnd()),
    };
  }).sort((a, b) => a.start_line - b.start_line || a.end_line - b.end_line);
}

if (require.main === module) {
  if (process.argv[2] === '--version') {
    process.stdout.write(ts.version + '\n');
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
