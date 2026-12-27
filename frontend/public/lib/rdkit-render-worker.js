/* Classic Web Worker for off-main-thread RDKit SVG rendering (CSP script-src 'self'). */
'use strict'

var DUMMY_ATOM_SMARTS_PATTERN = /\[#0(:\d+)?\]/g
var rdkitPromise = null

function ensureRDKit(rdkitScriptUrl, rdkitWasmUrl) {
  if (!rdkitPromise) {
    rdkitPromise = Promise.resolve()
      .then(function () {
        if (typeof self.initRDKitModule !== 'function') {
          self.importScripts(rdkitScriptUrl)
        }
        if (typeof self.initRDKitModule !== 'function') {
          throw new Error('RDKit 模块未初始化')
        }
        return self.initRDKitModule({
          locateFile: function (path) {
            if (path.endsWith('.wasm')) {
              return rdkitWasmUrl
            }
            return '/lib/' + path
          },
        })
      })
      .catch(function (error) {
        rdkitPromise = null
        throw error
      })
  }
  return rdkitPromise
}

function extractNaturalSize(svgString) {
  var widthMatch = /width=['"]([\d.]+)(?:px)?['"]/.exec(svgString)
  var heightMatch = /height=['"]([\d.]+)(?:px)?['"]/.exec(svgString)
  return {
    w: widthMatch ? Number.parseFloat(widthMatch[1]) : 0,
    h: heightMatch ? Number.parseFloat(heightMatch[1]) : 0,
  }
}

function parseRDKitHighlightDetails(rawDetails) {
  if (!rawDetails) return null
  try {
    var details = JSON.parse(rawDetails)
    var hasAtoms = Array.isArray(details.atoms) && details.atoms.length > 0
    var hasBonds = Array.isArray(details.bonds) && details.bonds.length > 0
    return hasAtoms || hasBonds ? details : null
  } catch {
    return null
  }
}

function normalizeWildcardSmarts(query) {
  return query.replace(DUMMY_ATOM_SMARTS_PATTERN, function (_match, atomMap) {
    return '[*' + (atomMap || '') + ']'
  })
}

function createValidQueryMol(rdkit, query) {
  var mol = typeof rdkit.get_qmol === 'function' ? rdkit.get_qmol(query) : rdkit.get_mol(query)
  if (mol && typeof mol.is_valid === 'function' && mol.is_valid()) {
    return mol
  }
  if (mol && typeof mol.delete === 'function') {
    mol.delete()
  }
  return null
}

function normalizeExactRGroupSmarts(rdkit, wildcardQuery) {
  var queryMol = null
  var normalizedMol = null
  try {
    queryMol = createValidQueryMol(rdkit, wildcardQuery)
    var normalizedSmiles = queryMol && typeof queryMol.get_smiles === 'function'
      ? queryMol.get_smiles()
      : ''
    if (!queryMol || !normalizedSmiles) return null

    normalizedMol = rdkit.get_mol(normalizedSmiles)
    var normalizedSmarts = normalizedMol && typeof normalizedMol.get_smarts === 'function'
      ? normalizedMol.get_smarts()
      : ''
    if (!normalizedMol || !normalizedMol.is_valid() || !normalizedSmarts) return null
    return normalizeWildcardSmarts(normalizedSmarts)
  } catch {
    return null
  } finally {
    if (queryMol && typeof queryMol.delete === 'function') queryMol.delete()
    if (normalizedMol && typeof normalizedMol.delete === 'function') normalizedMol.delete()
  }
}

function normalizeSmartsHighlightQuery(rdkit, query, matchMode) {
  var wildcardQuery = normalizeWildcardSmarts(query)
  if (matchMode !== 'exact') {
    return wildcardQuery
  }
  return normalizeExactRGroupSmarts(rdkit, wildcardQuery) || wildcardQuery
}

function createHighlightQueryMol(rdkit, query, queryFormat, matchMode) {
  if (queryFormat === 'smarts') {
    var normalizedQuery = normalizeSmartsHighlightQuery(rdkit, query, matchMode)
    return typeof rdkit.get_qmol === 'function'
      ? rdkit.get_qmol(normalizedQuery)
      : rdkit.get_mol(normalizedQuery)
  }
  return rdkit.get_mol(query)
}

function getHighlightDetails(rdkit, mol, highlightQuery, highlightQueryFormat, highlightMatchMode) {
  var query = typeof highlightQuery === 'string' ? highlightQuery.trim() : ''
  if (!query || typeof mol.get_substruct_match !== 'function') return null
  var queryMol = null
  try {
    queryMol = createHighlightQueryMol(rdkit, query, highlightQueryFormat, highlightMatchMode)
    if (!queryMol || !queryMol.is_valid()) return null
    return parseRDKitHighlightDetails(mol.get_substruct_match(queryMol))
  } catch {
    return null
  } finally {
    if (queryMol && typeof queryMol.delete === 'function') queryMol.delete()
  }
}

function createRDKitRenderOptions(width, height, highlightDetails) {
  var baseOptions = {
    width: width,
    height: height,
    bondLineWidth: 1.5,
    addStereoAnnotation: false,
  }
  if (!highlightDetails) return baseOptions
  return Object.assign({}, highlightDetails, baseOptions, {
    highlightColour: [1, 0.68, 0.18],
    highlightBondWidthMultiplier: 18,
    highlightRadius: 0.35,
  })
}

function renderMolecule(rdkit, payload) {
  var mol = null
  try {
    mol = rdkit.get_mol(payload.smiles)
    if (!mol || !mol.is_valid()) {
      throw new Error('无效的分子结构')
    }
    var highlightDetails = getHighlightDetails(
      rdkit,
      mol,
      payload.highlightQuery,
      payload.highlightQueryFormat,
      payload.highlightMatchMode,
    )
    var includeZoom = payload.includeZoom !== false
    var includeBase = payload.includeBase !== false
    var zoomSvg = ''
    var zoomNaturalSize = { w: 0, h: 0 }
    if (includeZoom) {
      zoomSvg = mol.get_svg_with_highlights(
        JSON.stringify(createRDKitRenderOptions(-1, -1, highlightDetails)),
      )
      zoomNaturalSize = extractNaturalSize(zoomSvg)
    }
    var svg = zoomSvg
    var svgNaturalSize = zoomNaturalSize
    if (includeBase) {
      svg = mol.get_svg_with_highlights(
        JSON.stringify(createRDKitRenderOptions(payload.width, payload.height, highlightDetails)),
      )
      svgNaturalSize = extractNaturalSize(svg)
      if (!includeZoom) {
        zoomSvg = svg
        zoomNaturalSize = svgNaturalSize
      }
    }
    return {
      svg: svg,
      zoomSvg: zoomSvg,
      svgNaturalSize: svgNaturalSize,
      zoomNaturalSize: zoomNaturalSize,
    }
  } finally {
    if (mol && typeof mol.delete === 'function') {
      mol.delete()
    }
  }
}

self.onmessage = async function (event) {
  var message = event.data || {}
  var id = message.id
  try {
    var rdkit = await ensureRDKit(message.rdkitScriptUrl, message.rdkitWasmUrl)
    if (message.type === 'preload') {
      self.postMessage({ id: id, ok: true })
      return
    }
    if (message.type === 'render') {
      var result = renderMolecule(rdkit, message)
      self.postMessage({ id: id, ok: true, result: result })
      return
    }
    self.postMessage({ id: id, ok: false, error: 'Unsupported worker message type' })
  } catch (error) {
    self.postMessage({
      id: id,
      ok: false,
      error: error instanceof Error ? error.message : String(error),
    })
  }
}
