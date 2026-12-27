/// <reference types="vitest" />
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import path from 'path'

/** Tests only: `import { X } from '@mui/icons-material'` loads all 10,000 icons, in every test file. Name each icon's own file. */
const oneIconAtATime = {
  name: 'one-icon-at-a-time', enforce: 'pre' as const,
  transform: (code: string, id: string) => (id.includes('/src/') && code.includes("'@mui/icons-material'")
    ? code.replace(/import \{([^}]+)\} from '@mui\/icons-material'/g, (_, names: string) => names.replace(/\/\/.*$/gm, '').split(',').map((n) => n.trim()).filter(Boolean)
      .map((n) => { const [icon, as] = n.split(/\s+as\s+/); return `import ${as || icon} from '@mui/icons-material/${icon}'` }).join(';'))
    : undefined),
}

export default defineConfig({
  // webui.py serves the built app under /app (not /) so it doesn't collide
  // with that file's own inline setup-wizard page at "/". Asset URLs in the
  // built index.html need this prefix or they resolve to webui.py's own
  // routes instead of the SPA's files.
  base: process.env.VITE_APP_BASE || '/app/',
  build: { outDir: process.env.VITE_WORKSPACE_UI === '1' ? 'dist-workspace' : 'dist' },
  plugins: [react(), ...(process.env.VITEST ? [oneIconAtATime] : [])],
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src'),
    },
  },
  // Vitest reuses everything above -- crucially the '@' alias, so a test
  // imports a module by exactly the same specifier the app does.
  test: {
    environment: 'jsdom',
    globals: true,
    setupFiles: './src/test/setup.ts',
    include: ['src/**/*.{test,spec}.{ts,tsx}'],
    testTimeout: 20000,      // above asyncUtilTimeout (setup.ts), so a slow wait fails as itself, not as a timeout
  },
  server: {
    port: 3000,
    proxy: {
      '/api': {
        target: 'http://localhost:8080',
        changeOrigin: true,
      },
    },
  },
})