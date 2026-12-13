// Lets node import desktop/plugin.js offline: the Desktop-provided modules become small stubs.
// host.request / host.navigate are plain properties so tests can swap in spies.
const STUBS = {
  '@hermes/plugin-sdk': `const C = () => null;
    export const Button = C, Codicon = C, EmptyState = C, ErrorState = C, Input = C, ListRow = C, SegmentedControl = C, Textarea = C;
    export const PALETTE_AREA = 'palette', ROUTES_AREA = 'routes', SIDEBAR_NAV_AREA = 'sidebar.nav', SETTINGS_PLUGINS_AREA = 'settings.plugins';
    export const cn = (...a) => a.filter(Boolean).join(' '), pluginSettingsHref = id => '/settings?plugin=' + id;
    export const host = { notify() {}, navigate() {}, request: async () => ({ ok: true }) };
    export const queryClient = { invalidateQueries: async () => {} };
    export const useQuery = () => ({});`,
  'react/jsx-runtime': 'export const Fragment = "f", jsx = () => null, jsxs = () => null;',
  react: 'export const useEffect = () => {}, useRef = v => ({ current: v }), useState = v => [v, () => {}], useSyncExternalStore = (_s, get) => get();'
}

export async function resolve(specifier, context, next) {
  if (specifier in STUBS) return { url: `data:text/javascript,${encodeURIComponent(STUBS[specifier])}`, shortCircuit: true }
  return next(specifier, context)
}
