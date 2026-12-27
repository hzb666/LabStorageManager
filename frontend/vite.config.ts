import path from "path"
import { readdir, readFile, stat, writeFile } from 'node:fs/promises'
import { promisify } from 'node:util'
import { brotliCompress, constants as zlibConstants, gzip } from 'node:zlib'
import { sentryVitePlugin } from '@sentry/vite-plugin'
import react from '@vitejs/plugin-react'
import { defineConfig, type Plugin, type PluginOption } from 'vite'

const escapeRegExp = (value: string) => value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')

const buildPackageGroupTest = (packages: string[]) =>
  new RegExp(
    `[\\\\/]node_modules[\\\\/](?:${packages.map(escapeRegExp).join('|')})[\\\\/](?!.*node_modules[\\\\/])`,
  )

const buildScopeGroupTest = (scopes: string[]) =>
  new RegExp(
    `[\\\\/]node_modules[\\\\/](?:${scopes.map(escapeRegExp).join('|')})[\\\\/][^\\\\/]+[\\\\/](?!.*node_modules[\\\\/])`,
  )

const codeSplittingGroups = [
  {
    name: 'vendor-react',
    priority: 20,
    includeDependenciesRecursively: false,
    test: buildPackageGroupTest(['react', 'react-dom', 'scheduler', 'react-router', 'react-router-dom']),
  },
  {
    name: 'vendor-query',
    priority: 15,
    includeDependenciesRecursively: false,
    test: buildPackageGroupTest(['@tanstack/react-query', '@tanstack/query-core']),
  },
  {
    name: 'vendor-table',
    priority: 15,
    includeDependenciesRecursively: false,
    test: buildPackageGroupTest([
      '@tanstack/react-table',
      '@tanstack/table-core',
      '@tanstack/react-virtual',
      '@tanstack/virtual-core',
    ]),
  },
  {
    name: 'vendor-ui',
    priority: 10,
    includeDependenciesRecursively: false,
    test: buildPackageGroupTest(['lucide-react', 'clsx', 'tailwind-merge', 'class-variance-authority']),
  },
  {
    name: 'vendor-form',
    priority: 10,
    includeDependenciesRecursively: false,
    test: buildPackageGroupTest(['react-hook-form', '@hookform/resolvers', 'valibot']),
  },
  {
    name: 'vendor-utils',
    priority: 10,
    includeDependenciesRecursively: false,
    test: buildPackageGroupTest(['axios', 'dayjs', 'zustand']),
  },
  {
    name: 'vendor-radix',
    priority: 10,
    includeDependenciesRecursively: false,
    test: buildScopeGroupTest(['@radix-ui', '@floating-ui']),
  },
  {
    name: 'vendor-pinyin',
    priority: 10,
    includeDependenciesRecursively: false,
    test: buildPackageGroupTest(['pinyin-pro']),
  },
  {
    name: 'vendor-sentry',
    priority: 10,
    includeDependenciesRecursively: false,
    test: buildScopeGroupTest(['@sentry']),
  },
  {
    name: 'vendor-rdkit',
    priority: 10,
    includeDependenciesRecursively: false,
    test: buildPackageGroupTest(['@rdkit/rdkit']),
  },
  {
    name: 'vendor-ketcher',
    priority: 10,
    includeDependenciesRecursively: false,
    test: buildPackageGroupTest(['ketcher-react', 'ketcher-core']),
  },
]

const gzipAsync = promisify(gzip)
const brotliCompressAsync = promisify(brotliCompress)
const COMPRESSIBLE_ASSET_RE = /\.(?:js|mjs|css|html|json|svg|wasm)$/i
const MIN_COMPRESS_SIZE = 1024
const uploadSentrySourceMaps = Boolean(
  process.env.SENTRY_AUTH_TOKEN && process.env.SENTRY_ORG && process.env.SENTRY_PROJECT
)

async function collectFiles(dir: string): Promise<string[]> {
  const entries = await readdir(dir, { withFileTypes: true })
  const files = await Promise.all(entries.map(async (entry) => {
    const fullPath = path.join(dir, entry.name)
    if (entry.isDirectory()) {
      return collectFiles(fullPath)
    }
    return [fullPath]
  }))
  return files.flat()
}

function createDualCompressionPlugin(): Plugin {
  let outputDir = ''

  return {
    name: 'app:dual-compression',
    apply: 'build',
    enforce: 'post',
    configResolved(config) {
      outputDir = path.isAbsolute(config.build.outDir)
        ? config.build.outDir
        : path.resolve(config.root, config.build.outDir)
    },
    async closeBundle() {
      const files = (await collectFiles(outputDir)).filter((filePath) =>
        COMPRESSIBLE_ASSET_RE.test(filePath)
      )

      await Promise.all(files.map(async (filePath) => {
        const fileStat = await stat(filePath)
        if (fileStat.size < MIN_COMPRESS_SIZE) {
          return
        }

        const content = await readFile(filePath)
        const [gzipContent, brotliContent] = await Promise.all([
          gzipAsync(content, { level: zlibConstants.Z_BEST_COMPRESSION }),
          brotliCompressAsync(content, {
            params: {
              [zlibConstants.BROTLI_PARAM_MODE]: zlibConstants.BROTLI_MODE_GENERIC,
              [zlibConstants.BROTLI_PARAM_QUALITY]: zlibConstants.BROTLI_MAX_QUALITY,
            },
          }),
        ])

        await Promise.all([
          writeFile(`${filePath}.gz`, gzipContent),
          writeFile(`${filePath}.br`, brotliContent),
        ])
      }))
    },
  }
}

function createKetcherTrimPlugin(): Plugin {
  const emptyMacromoleculesPath = path.resolve(
    __dirname,
    './src/components/chem/stubs/EmptyMacromoleculesEditor.ts',
  )
  const emptyMiewPath = path.resolve(
    __dirname,
    './src/components/chem/stubs/EmptyMiew.ts',
  )

  return {
    name: 'app:ketcher-trim',
    enforce: 'pre',
    resolveId(source, importer) {
      if (source === 'miew-react') {
        return emptyMiewPath
      }
      if (
        importer &&
        importer.replace(/\\/g, '/').includes('/node_modules/ketcher-react/') &&
        /^\.\/index\.modern-[a-f0-9]+(?:\.js)?$/.test(source)
      ) {
        return emptyMacromoleculesPath
      }
      return null
    },
  }
}

function createPlugins(): PluginOption[] {
  const plugins: PluginOption[] = [
    createKetcherTrimPlugin(),
    react(),
    createDualCompressionPlugin(),
  ]

  if (uploadSentrySourceMaps) {
    plugins.push(sentryVitePlugin({
      authToken: process.env.SENTRY_AUTH_TOKEN,
      org: process.env.SENTRY_ORG,
      project: process.env.SENTRY_PROJECT,
      sourcemaps: {
        filesToDeleteAfterUpload: ['dist/**/*.map'],
      },
    }))
  }

  return plugins
}

// https://vite.dev/config/
export default defineConfig({
  plugins: createPlugins(),
  define: {
    global: 'globalThis',
  },
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "./src"),
    },
  },
  // 依赖预构建优化
  optimizeDeps: {
    include: ['react', 'react-dom', 'react-router-dom', 'axios'],
  },
  build: {
    // 目标浏览器
    target: 'es2020',
    // 启用 CSS 代码压缩
    cssMinify: true,
    // 启用代码压缩
    minify: 'esbuild',
    // 仅在上传到 Sentry 时生成隐藏 sourcemap；上传后删除 .map 文件。
    sourcemap: uploadSentrySourceMaps ? 'hidden' : false,
    // 块大小警告限制
    chunkSizeWarningLimit: 500,
    rolldownOptions: {
      checks: {
        pluginTimings: false,
      },
      output: {
        // 手动分割代码块（关闭递归吸入依赖，避免 React 等基础库被卷入 Ketcher 分包）
        codeSplitting: {
          includeDependenciesRecursively: false,
          groups: codeSplittingGroups,
        },
      },
    },
  },
})
