import adapter from '@sveltejs/adapter-static';
import { vitePreprocess } from '@sveltejs/vite-plugin-svelte';

// SPA-mode static build. FastAPI serves /api/v1/* and falls through
// to the static bundle for every other path; the SvelteKit client
// router takes over once index.html loads. `fallback: 'index.html'`
// is the SPA-mode trigger — every non-asset URL gets the same shell.
export default {
	preprocess: vitePreprocess(),
	kit: {
		adapter: adapter({ fallback: 'index.html' })
	}
};
