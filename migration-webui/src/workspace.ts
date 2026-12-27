/** The interface (27 Dec 2026: live). `VITE_WORKSPACE_UI=0 npm run build` still makes the previous one. */
export const workspaceUI = import.meta.env.VITE_WORKSPACE_UI !== '0'
export const appBase = (import.meta.env.BASE_URL || '/app/').replace(/\/$/, '')
export const appLink = (path: string) => `${appBase}${path.startsWith('/') ? path : `/${path}`}`
