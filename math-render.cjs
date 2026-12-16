'use strict';

// A finite JSON-in / JSON-out worker. It never starts or connects to a browser.
// All formulae in a request share a runtime; the process exits after the batch.
const fs = require('node:fs');
const katex = require('katex');
require('katex/contrib/mhchem');
const { mathjax } = require('mathjax-full/js/mathjax.js');
const { MathML } = require('mathjax-full/js/input/mathml.js');
const { SVG } = require('mathjax-full/js/output/svg.js');
const { liteAdaptor } = require('mathjax-full/js/adaptors/liteAdaptor.js');
const { RegisterHTMLHandler } = require('mathjax-full/js/handlers/html.js');

const MAX_INPUT_BYTES = 1024 * 1024;
const MAX_FORMULAE = 128;
const MAX_FORMULA_CHARACTERS = 32768;
const MAX_SVG_BYTES = 4 * 1024 * 1024;
const MAX_OUTPUT_BYTES = 8 * 1024 * 1024;
const EM = 18;
const EX = 9;
const CONTAINER_WIDTH = 720;
const ENGINE = 'KaTeX 0.18.2 MathML / MathJax 3.2.2 SVG';
const adaptor = liteAdaptor({ fontSize: EM });
RegisterHTMLHandler(adaptor);
const MATHML_NAMESPACE = 'http://www.w3.org/1998/Math/MathML';
// KaTeX 0.18.2 deliberately leaves MathML align tags to web CSS. Its pinned
// parse tree retains the already-expanded tags; render those with KaTeX's own
// builders before passing proper mlabeledtr rows to MathJax. The private
// command can only be used while rendering one of those internal tag trees.
const AST_COMMAND = '\\mdplusNativeTagTree';
let activeTagTree = null;
katex.__defineFunction({
  type: 'ordgroup',
  names: [AST_COMMAND],
  numArgs: 0,
  handler: () => {
    if (activeTagTree === null) throw new Error('Undefined control sequence: ' + AST_COMMAND);
    return { type: 'ordgroup', mode: 'math', body: activeTagTree };
  },
});

function mathElement(markup) {
  const parsed = adaptor.parse(markup, 'text/html');
  const elements = adaptor.tags(adaptor.body(parsed), 'math');
  if (elements.length !== 1) throw new Error('KaTeX did not produce one MathML document.');
  return elements[0];
}

function formulaMathML(source, options) {
  const root = mathElement(katex.renderToString(source, options));
  const taggedArrays = [];
  function collect(value) {
    if (Array.isArray(value)) {
      value.forEach(collect);
    } else if (value && typeof value === 'object') {
      if (value.type === 'array' && value.tags) taggedArrays.push(value.tags);
      for (const [key, child] of Object.entries(value)) {
        if (key !== 'loc' && key !== 'tags') collect(child);
      }
    }
  }
  const arrays = adaptor
    .tags(root, 'mtable')
    .filter((table) =>
      adaptor
        .childNodes(table)
        .some((row) =>
          adaptor
            .childNodes(row)
            .some((cell) => adaptor.getAttribute(cell, 'class') === 'mml-eqn-num'),
        ),
    );
  if (arrays.length) {
    collect(katex.__parse(source, { ...options, macros: {} }));
    if (arrays.length !== taggedArrays.length)
      throw new Error('Equation tag structure is inconsistent.');
    let number = 0;
    arrays.forEach((table, tableIndex) => {
      const tags = taggedArrays[tableIndex];
      adaptor.childNodes(table).forEach((row, rowIndex) => {
        const cells = adaptor.childNodes(row);
        const label = cells.find((cell) => adaptor.getAttribute(cell, 'class') === 'mml-eqn-num');
        if (!label) return;
        const tag = tags[rowIndex];
        if (Array.isArray(tag)) {
          try {
            activeTagTree = tag;
            const tagRoot = mathElement(
              katex.renderToString(AST_COMMAND, { ...options, macros: {} }),
            );
            const semantics = adaptor.firstChild(tagRoot);
            adaptor.append(label, adaptor.firstChild(semantics));
          } finally {
            activeTagTree = null;
          }
        } else if (tag) {
          adaptor.append(
            label,
            adaptor.node('mtext', {}, [adaptor.text(`(${++number})`)], MATHML_NAMESPACE),
          );
        }
        const replacement = adaptor.node('mlabeledtr', {}, [], MATHML_NAMESPACE);
        adaptor.append(replacement, label);
        for (const cell of cells) {
          if (cell !== label && adaptor.getAttribute(cell, 'class') !== 'mtr-glue')
            adaptor.append(replacement, cell);
        }
        adaptor.replace(replacement, row);
      });
    });
  }
  // A standalone \tag is encoded as empty percentage cells around the body.
  // mlabeledtr expresses the same centering without browser table CSS.
  for (const table of adaptor.tags(root, 'mtable')) {
    if (adaptor.getAttribute(table, 'width') !== '100%') continue;
    const rows = adaptor.childNodes(table);
    if (rows.length !== 1) continue;
    const cells = adaptor.childNodes(rows[0]);
    if (
      cells.length !== 4 ||
      adaptor.getAttribute(cells[0], 'width') !== '50%' ||
      adaptor.getAttribute(cells[2], 'width') !== '50%'
    )
      continue;
    const row = adaptor.node('mlabeledtr', {}, [], MATHML_NAMESPACE);
    adaptor.append(row, cells[3]);
    adaptor.append(row, cells[1]);
    adaptor.replace(row, rows[0]);
    adaptor.removeAttribute(table, 'width');
  }
  // SVG uses the visible branch only. MathJax's semantics wrapper does not
  // propagate a top-level labeled table's horizontal padding to its parent.
  // Removing the nonvisual annotation also prevents that offset from clipping
  // right-hand tags and shifting the equation away from the page center.
  const semantics = adaptor.firstChild(root);
  if (semantics && adaptor.kind(semantics) === 'semantics') {
    adaptor.replace(adaptor.firstChild(semantics), semantics);
  }
  return adaptor.outerHTML(root);
}

function dimension(value, fallback, reference = CONTAINER_WIDTH) {
  if (typeof value !== 'string') return fallback;
  const amount = Number.parseFloat(value);
  if (!Number.isFinite(amount)) return fallback;
  if (value.endsWith('ex')) return amount * EX;
  if (value.endsWith('em')) return amount * EM;
  if (value.endsWith('%')) return (amount / 100) * reference;
  return amount;
}

function finiteLayout(svg, width, height) {
  // MathJax 3.2.2 places equation tags in 1-unit SVG viewports whose contents
  // overflow to a browser's percentage width. Qt clips those viewports. Resolve
  // that SVG layout once, preserving both the equation and its left/right tag.
  const visit = (parent) => {
    for (const child of [...adaptor.childNodes(parent)]) {
      if (adaptor.kind(child) === '#text') continue;
      if (
        adaptor.kind(child) === 'svg' &&
        (adaptor.getAttribute(child, 'data-table') || adaptor.getAttribute(child, 'data-labels'))
      ) {
        const box = (adaptor.getAttribute(child, 'viewBox') || '').trim().split(/\s+/).map(Number);
        if (box.length !== 4 || !box.every(Number.isFinite) || box[2] <= 0 || box[3] <= 0) {
          throw new Error('Equation numbering has an invalid SVG viewport.');
        }
        const scale = Math.min(width / box[2], height / box[3]);
        const align = adaptor.getAttribute(child, 'preserveAspectRatio') || 'xMidYMid';
        const anchor = align.startsWith('xMin') ? 0 : align.startsWith('xMax') ? 1 : 0.5;
        const x = (width - box[2] * scale) * anchor - box[0] * scale;
        const y = (height - box[3] * scale) / 2 - box[1] * scale;
        const group = adaptor.node(
          'g',
          {
            transform: `translate(${x},${y}) scale(${scale})`,
          },
          [],
          'http://www.w3.org/2000/svg',
        );
        for (const node of [...adaptor.childNodes(child)]) adaptor.append(group, node);
        adaptor.replace(group, child);
        visit(group);
      } else {
        visit(child);
      }
    }
  };
  visit(svg);
  if (!adaptor.getAttribute(svg, 'viewBox')) {
    adaptor.setAttribute(svg, 'viewBox', `0 0 ${width} ${height}`);
  }
}

function renderFormula(request) {
  if (
    !request ||
    typeof request.source !== 'string' ||
    request.source.length > MAX_FORMULA_CHARACTERS
  ) {
    return { error: 'Formula input is missing or exceeds the prototype limit.' };
  }
  // Keep the production parser and trust:false policy. A fresh macros object
  // gives \gdef its proper group semantics without leaking to another formula.
  // MathJax only lays out the resulting MathML; it never reparses TeX.
  const mathmlInput = new MathML();
  const svgOutput = new SVG({ fontCache: 'none' });
  const document = mathjax.document('', { InputJax: mathmlInput, OutputJax: svgOutput });
  try {
    const markup = formulaMathML(request.source, {
      output: 'mathml',
      displayMode: request.display !== false,
      throwOnError: true,
      trust: false,
      macros: {},
      maxExpand: 1000,
    });
    const container = document.convert(markup, {
      display: request.display !== false,
      em: EM,
      ex: EX,
      containerWidth: CONTAINER_WIDTH,
    });
    const svg = adaptor.firstChild(container);
    if (!svg || adaptor.kind(svg) !== 'svg') {
      throw new Error('MathJax did not produce an SVG document.');
    }
    const box = (adaptor.getAttribute(svg, 'viewBox') || '0 0 1 1').trim().split(/\s+/).map(Number);
    const width = Math.max(
      dimension(adaptor.getAttribute(svg, 'width'), (box[2] / 1000) * EM),
      dimension(adaptor.getStyle(svg, 'min-width'), 0),
      1,
    );
    const height = Math.max(
      1,
      dimension(adaptor.getAttribute(svg, 'height'), (box[3] / 1000) * EM),
    );
    if (![width, height].every((value) => Number.isFinite(value) && value > 0)) {
      throw new Error('MathJax produced invalid SVG dimensions.');
    }
    if (box.length === 4 && (box[2] <= 0 || box[3] <= 0)) {
      const scale = box[2] > 0 ? width / box[2] : box[3] > 0 ? height / box[3] : EM / 1000;
      box[2] = Math.max(box[2], width / scale);
      box[3] = Math.max(box[3], height / scale);
      adaptor.setAttribute(svg, 'viewBox', box.join(' '));
    }
    adaptor.setAttribute(svg, 'width', `${width}px`);
    adaptor.setAttribute(svg, 'height', `${height}px`);
    finiteLayout(svg, width, height);
    adaptor.setAttribute(svg, 'color', 'currentColor');
    let output = adaptor.outerHTML(svg).replace(/\sstyle="vertical-align:[^"]*"/g, '');
    // MathJax's server SVG needs these presentation values outside its web CSS.
    output = output.replace(
      /<(rect|line|path)([^>]*\bdata-(?:frame|line)(?:="[^"]*")?[^>]*)>/g,
      '<$1 stroke-width="70" fill="none"$2>',
    );
    if (Buffer.byteLength(output, 'utf8') > MAX_SVG_BYTES) {
      throw new Error('Formula SVG exceeds the prototype output limit.');
    }
    return { svg: output, width, height, engine: ENGINE };
  } catch (error) {
    return { error: String(error.message || error), engine: ENGINE };
  } finally {
    document.clear();
  }
}

try {
  const input = fs.readFileSync(0);
  if (input.length > MAX_INPUT_BYTES) throw new Error('Formula batch is too large.');
  const payload = JSON.parse(input.toString('utf8'));
  if (!Array.isArray(payload) || payload.length > MAX_FORMULAE) {
    throw new Error('Expected an array of at most 128 formulae.');
  }
  const results = [];
  let outputBytes = 2;
  for (const request of payload) {
    let rendered = renderFormula(request);
    const bytes = Buffer.byteLength(JSON.stringify(rendered), 'utf8') + 1;
    const errorReserve = (payload.length - results.length) * 256;
    if (outputBytes + bytes + errorReserve > MAX_OUTPUT_BYTES) {
      rendered = {
        error: 'Formula batch exceeds the prototype output limit.',
        engine: ENGINE,
      };
    }
    outputBytes += Buffer.byteLength(JSON.stringify(rendered), 'utf8') + 1;
    results.push(rendered);
  }
  process.stdout.write(JSON.stringify(results));
} catch (error) {
  process.stderr.write(String(error.message || error));
  process.exitCode = 1;
}
