import { sveltekit } from '@sveltejs/kit/vite';
import { defineConfig } from 'vite';

// During `npm run dev` the frontend runs on :5173 and the FastAPI
// backend on :8000. The proxy here forwards /api/* to the backend so
// the same fetch('/api/v1/...') paths the production bundle uses
// also work in dev — no environment-aware base URL plumbing needed.
export default defineConfig({
	plugins: [sveltekit()],
	server: {
		proxy: {
			'/api': 'http://localhost:8000'
		}
	}
});
