#!/usr/bin/env node
'use strict';

const fs = require('fs');

if (process.argv.length < 4) {
  console.error('Usage: ua-arch-analyze.js <input.json> <output.json>');
  process.exit(1);
}

const inputPath = process.argv[2];
const outputPath = process.argv[3];

let input;
try {
  input = JSON.parse(fs.readFileSync(inputPath, 'utf8'));
} catch (e) {
  console.error('Failed to read input:', e.message);
  process.exit(1);
}

const { fileNodes, importEdges, allEdges } = input;

const nodeMap = new Map();
for (const n of fileNodes) {
  nodeMap.set(n.id, n);
}

// ---------- Enhanced Directory Grouping ----------
// Group by meaningful subdirectory:
// sever/ -> second segment (api, core, config, control, ...)
// Fontend/ -> second segment (src, etc; root configs stay under "Fontend")
// fontend_v3/ -> second segment (src, root configs stay under "fontend_v3")
// Root files -> first segment or root
// .agents/ -> .agents (ignore subdirs)

function getDirGroup(filePath) {
  const parts = filePath.split('/').filter(Boolean);

  // .agents subdirectories all go to .agents
  if (parts[0] === '.agents') return '.agents';

  // Root-level files
  if (parts.length === 1) return parts[0];

  // Top-level dirs we expand one level deeper
  if (parts[0] === 'sever') {
    // sever/ subdirectory level
    if (parts.length >= 2) {
      // Special: flatten sever/tests -> 'tests', sever/api/... -> 'api', etc
      // But keep sever/.playwright-mcp as a separate group
      return 'sever/' + parts[1];
    }
    return 'sever';
  }

  if (parts[0] === 'fontend_v3') {
    // Keep fontend_v3/src/* subdirs grouped as 'fontend_v3/src'
    // But root configs as 'fontend_v3/config' etc
    if (parts.length >= 2) {
      return 'fontend_v3/' + parts[1];
    }
    return 'fontend_v3';
  }

  if (parts[0] === 'Fontend') {
    if (parts.length >= 2) {
      return 'Fontend/' + parts[1];
    }
    return 'Fontend';
  }

  // .mimocode goes together
  if (parts[0] === '.mimocode') return '.mimocode';

  // .understand-anything
  if (parts[0] === '.understand-anything') return '.understand-anything';

  // First segment for everything else
  return parts[0];
}

const directoryGroups = {};
for (const n of fileNodes) {
  const group = getDirGroup(n.filePath);
  if (!directoryGroups[group]) directoryGroups[group] = [];
  directoryGroups[group].push(n.id);
}

// ---------- Node Type Grouping ----------
const nodeTypeGroups = {};
for (const n of fileNodes) {
  const t = n.type;
  if (!nodeTypeGroups[t]) nodeTypeGroups[t] = [];
  nodeTypeGroups[t].push(n.id);
}

// ---------- Import Adjacency ----------
const fanOut = {};
const fanIn = {};
for (const n of fileNodes) {
  fanOut[n.id] = 0;
  fanIn[n.id] = 0;
}

const dirImportMatrix = {};
for (const g of Object.keys(directoryGroups)) dirImportMatrix[g] = {};

for (const e of importEdges) {
  if (fanOut[e.source] !== undefined) fanOut[e.source]++;
  if (fanIn[e.target] !== undefined) fanIn[e.target]++;

  const srcN = nodeMap.get(e.source);
  const tgtN = nodeMap.get(e.target);
  if (srcN && tgtN) {
    const sg = getDirGroup(srcN.filePath);
    const tg = getDirGroup(tgtN.filePath);
    if (!dirImportMatrix[sg]) dirImportMatrix[sg] = {};
    if (!dirImportMatrix[sg][tg]) dirImportMatrix[sg][tg] = 0;
    dirImportMatrix[sg][tg]++;
  }
}

const topFanIn = Object.entries(fanIn)
  .filter(([k,v]) => v > 0).sort((a,b) => b[1]-a[1]).slice(0,20)
  .reduce((a,[k,v]) => { a[k]=v; return a; }, {});
const topFanOut = Object.entries(fanOut)
  .filter(([k,v]) => v > 0).sort((a,b) => b[1]-a[1]).slice(0,20)
  .reduce((a,[k,v]) => { a[k]=v; return a; }, {});

// ---------- Cross-Category ----------
const crossCategoryEdges = {};
for (const e of allEdges) {
  const sn = nodeMap.get(e.source);
  const tn = nodeMap.get(e.target);
  if (!sn || !tn) continue;
  const key = `${sn.type}->${tn.type}:${e.type}`;
  if (!crossCategoryEdges[key]) crossCategoryEdges[key] = { fromType: sn.type, toType: tn.type, edgeType: e.type, count: 0 };
  crossCategoryEdges[key].count++;
}
const crossCategoryList = Object.values(crossCategoryEdges).sort((a,b) => b.count - a.count);

// ---------- Inter-Group Imports ----------
const interGroupImports = [];
for (const [fg, tgts] of Object.entries(dirImportMatrix)) {
  for (const [tg, cnt] of Object.entries(tgts)) {
    if (fg !== tg) interGroupImports.push({ from: fg, to: tg, count: cnt });
  }
}
interGroupImports.sort((a,b) => b.count - a.count);

// ---------- Intra-Group Density ----------
const intraGroupDensity = {};
for (const [group, ids] of Object.entries(directoryGroups)) {
  let internal = 0, total = 0;
  const idSet = new Set(ids);
  for (const e of importEdges) {
    if (idSet.has(e.source)) {
      total++;
      if (idSet.has(e.target)) internal++;
    }
    if (idSet.has(e.target) && !idSet.has(e.source)) total++;
  }
  intraGroupDensity[group] = {
    internalEdges: internal,
    totalEdges: total,
    density: total > 0 ? Math.round((internal/total)*100)/100 : 0
  };
}

// ---------- Pattern Matching ----------
const dirPatterns = {
  'routes': 'api', 'api': 'api', 'controllers': 'api', 'endpoints': 'api', 'handlers': 'api',
  'services': 'service', 'service': 'service', 'core': 'service', 'lib': 'domain',
  'domain': 'service', 'logic': 'service',
  'models': 'data', 'db': 'data', 'data': 'data', 'persistence': 'data',
  'repository': 'data', 'entities': 'data',
  'components': 'ui', 'views': 'ui', 'pages': 'ui', 'ui': 'ui',
  'middleware': 'middleware',
  'utils': 'utility', 'helpers': 'utility', 'common': 'utility', 'shared': 'utility', 'tools': 'utility',
  'config': 'config', 'constants': 'config', 'env': 'config', 'settings': 'config',
  'tests': 'test', 'test': 'test', '__tests__': 'test', 'spec': 'test',
  'types': 'types', 'interfaces': 'types', 'schemas': 'types', 'contracts': 'types', 'dtos': 'types',
  'hooks': 'hooks', 'store': 'state', 'state': 'state',
  'migrations': 'data', 'management': 'config', 'commands': 'config',
  'templatetags': 'utility', 'signals': 'service', 'serializers': 'api',
  'cmd': 'entry', 'internal': 'service', 'pkg': 'utility',
  'dto': 'types', 'request': 'types', 'response': 'types', 'entity': 'data',
  'controller': 'api', 'routers': 'api', 'composables': 'service', 'blueprints': 'api',
  'mailers': 'service', 'jobs': 'service', 'channels': 'service',
  'bin': 'entry', 'docs': 'documentation', 'documentation': 'documentation', 'wiki': 'documentation',
  'deploy': 'infrastructure', 'deployment': 'infrastructure', 'infra': 'infrastructure',
  'infrastructure': 'infrastructure', '.github': 'ci-cd', '.gitlab': 'ci-cd', '.circleci': 'ci-cd',
  'k8s': 'infrastructure', 'kubernetes': 'infrastructure', 'helm': 'infrastructure', 'charts': 'infrastructure',
  'terraform': 'infrastructure', 'tf': 'infrastructure', 'docker': 'infrastructure',
  'sql': 'data', 'database': 'data', 'schema': 'data',
  'recovery': 'recovery', 'workers': 'worker', 'worker': 'worker',
  'control': 'control', 'startup': 'startup', 'telemetry': 'monitoring',
  'upload_queue': 'uploader', 'observer': 'monitoring',
  'browser_controller': 'browser-automation',
  '.playwright-mcp': 'browser-automation',
};

function matchFilePattern(filePath) {
  const name = filePath.split('/').pop();
  const ext = name.split('.').pop();
  if (/\.test\./.test(name) || /\.spec\./.test(name) || /^test_/.test(name)) return 'test';
  if (name.endsWith('.d.ts')) return 'types';
  if (name === 'index.ts' || name === 'index.js' || name === '__init__.py') return 'entry';
  if (name === 'runtime.py') return 'entry';
  if (name === 'manage.py' || name === 'wsgi.py' || name === 'asgi.py') return 'config';
  if (name === 'package.json' || name === 'tsconfig.json' || name === 'vite.config.ts') return 'config';
  if (name === 'tailwind.config.js' || name === 'postcss.config.js') return 'config';
  if (/^Dockerfile/.test(name)) return 'infrastructure';
  if (/^docker-compose/.test(name)) return 'infrastructure';
  if (/\.tf$/.test(name) || /\.tfvars$/.test(name)) return 'infrastructure';
  if (name === 'nginx.conf') return 'infrastructure';
  if (name === '.gitlab-ci.yml' || name === 'Jenkinsfile') return 'ci-cd';
  if (name.endsWith('.sql')) return 'data';
  if (name.endsWith('.graphql') || name.endsWith('.gql') || name.endsWith('.proto')) return 'types';
  if (name.endsWith('.md') || name.endsWith('.rst') || name.endsWith('.mdx')) return 'documentation';
  return null;
}

const patternMatches = {};
for (const [group, ids] of Object.entries(directoryGroups)) {
  const lastSeg = group.split('/').pop();
  let matched = dirPatterns[lastSeg];
  if (!matched) matched = dirPatterns[group];

  if (matched) {
    patternMatches[group] = matched;
  } else {
    const fps = new Set();
    for (const id of ids) {
      const n = nodeMap.get(id);
      if (n) { const p = matchFilePattern(n.filePath); if (p) fps.add(p); }
    }
    if (fps.size === 1) patternMatches[group] = [...fps][0];
    else if (fps.size > 1) patternMatches[group] = 'mixed';
  }
}

// ---------- Deployment Topology ----------
const infraFiles = [];
let hasDocker=false, hasCompose=false, hasK8s=false, hasTF=false, hasCI=false;

for (const n of fileNodes) {
  const fp = n.filePath, name = fp.split('/').pop();
  if (/^Dockerfile/.test(name)) { hasDocker = true; infraFiles.push(fp); }
  if (/^docker-compose/.test(name)) { hasCompose = true; infraFiles.push(fp); }
  if (/\.tf$/.test(name)) { hasTF = true; infraFiles.push(fp); }
  if (fp.includes('.github/workflows') || name === '.gitlab-ci.yml' || name === 'Jenkinsfile') { hasCI = true; infraFiles.push(fp); }
  if (name === 'nginx.conf' || fp.includes('k8s') || fp.includes('kubernetes') || fp.includes('helm')) { infraFiles.push(fp); }
  if (n.type === 'service' && !infraFiles.includes(fp)) infraFiles.push(fp);
}

const deploymentTopology = {
  hasDockerfile: hasDocker, hasCompose, hasK8s, hasTerraform: hasTF, hasCI,
  infraFiles: [...new Set(infraFiles)]
};

// ---------- Data Pipeline ----------
const schemaFiles = [], migrationFiles = [], dataModelFiles = [], apiHandlerFiles = [];
for (const n of fileNodes) {
  const fp = n.filePath, name = fp.split('/').pop();
  if (name.endsWith('.sql') && fp.includes('schema')) schemaFiles.push(fp);
  if (name.endsWith('.sql') && (fp.includes('migration') || fp.includes('migrate'))) migrationFiles.push(fp);
  if (fp.includes('/models/') || fp.includes('/entities/') || fp.includes('/entity/')) dataModelFiles.push(fp);
  if (fp.includes('/routes/') || fp.includes('/api/') || fp.includes('/controllers/')) apiHandlerFiles.push(fp);
}
for (const n of fileNodes) {
  if (n.type === 'table') {
    if (n.filePath.includes('migration')) migrationFiles.push(n.filePath);
    else schemaFiles.push(n.filePath);
  }
}
const dataPipeline = {
  schemaFiles: [...new Set(schemaFiles)],
  migrationFiles: [...new Set(migrationFiles)],
  dataModelFiles: [...new Set(dataModelFiles)],
  apiHandlerFiles: [...new Set(apiHandlerFiles)]
};

// ---------- Documentation Coverage ----------
const docFiles = fileNodes.filter(n => n.type === 'document' || n.filePath.endsWith('.md'));
const docGroups = new Set();
for (const n of docFiles) docGroups.add(getDirGroup(n.filePath));
const allGroups = Object.keys(directoryGroups);
const undocumented = allGroups.filter(g => !docGroups.has(g));
const docCoverage = {
  groupsWithDocs: docGroups.size,
  totalGroups: allGroups.length,
  coverageRatio: allGroups.length > 0 ? Math.round((docGroups.size/allGroups.length)*100)/100 : 0,
  undocumentedGroups: undocumented
};

// ---------- Dependency Direction ----------
const depM = {};
for (const e of importEdges) {
  const sn = nodeMap.get(e.source), tn = nodeMap.get(e.target);
  if (!sn || !tn) continue;
  const sg = getDirGroup(sn.filePath), tg = getDirGroup(tn.filePath);
  if (sg === tg) continue;
  const k = `${sg}|${tg}`;
  if (!depM[k]) depM[k] = { from: sg, to: tg, count: 0 };
  depM[k].count++;
}
const pairs = {};
for (const [,v] of Object.entries(depM)) {
  const rk = `${v.to}|${v.from}`;
  const rc = depM[rk] ? depM[rk].count : 0;
  const pk = [v.from, v.to].sort().join('::');
  if (!pairs[pk]) pairs[pk] = { a: v.from, b: v.to, aToB: 0, bToA: 0 };
  if (v.from === pairs[pk].a) pairs[pk].aToB += v.count;
  else pairs[pk].bToA += v.count;
}
const dependencyDirection = [];
for (const [,v] of Object.entries(pairs)) {
  if (v.aToB > v.bToA) dependencyDirection.push({ dependent: v.a, dependsOn: v.b });
  else if (v.bToA > v.aToB) dependencyDirection.push({ dependent: v.b, dependsOn: v.a });
}

// ---------- File Stats ----------
const fileStats = {
  totalFileNodes: fileNodes.length,
  filesPerGroup: Object.fromEntries(Object.entries(directoryGroups).map(([k,v]) => [k, v.length])),
  nodeTypeCounts: Object.fromEntries(Object.entries(nodeTypeGroups).map(([k,v]) => [k, v.length]))
};

// ---------- Node->Group mapping ----------
const nodeDirGroups = {};
for (const n of fileNodes) {
  nodeDirGroups[n.id] = getDirGroup(n.filePath);
}

// ---------- Output ----------
const result = {
  scriptCompleted: true,
  directoryGroups,
  nodeTypeGroups,
  crossCategoryEdges: crossCategoryList,
  interGroupImports,
  intraGroupDensity,
  patternMatches,
  deploymentTopology,
  dataPipeline,
  docCoverage,
  dependencyDirection,
  fileStats,
  fileFanIn: topFanIn,
  fileFanOut: topFanOut,
  nodeDirGroups
};

fs.writeFileSync(outputPath, JSON.stringify(result, null, 2), 'utf8');
console.log(`Analysis complete. Output written to ${outputPath}`);
