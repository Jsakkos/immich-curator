<script lang="ts">
	import { goto } from '$app/navigation';
	import { page } from '$app/state';
	import { getConfig, type ConfigStatus } from '$lib/api/config';
	import { ApiError } from '$lib/api/people';

	let { children } = $props();

	// First-run gate. SvelteKit is SPA-mode (adapter-static + index.html
	// fallback); FastAPI doesn't know about the client routes, so the
	// redirect happens here on mount. Cleared once both keys are present
	// so the user isn't redirected mid-flow if a key gets cleared by an
	// admin while the page is open.
	let status = $state<ConfigStatus | null>(null);
	let statusError = $state<string | null>(null);

	async function loadStatus() {
		try {
			status = await getConfig();
			statusError = null;
		} catch (e) {
			statusError = e instanceof ApiError ? e.message : 'Failed to load settings.';
			status = null;
		}
	}

	$effect(() => {
		loadStatus();
	});

	$effect(() => {
		// Re-evaluate after every page change so a cleared key during the
		// session redirects the next navigation, not just the first load.
		const route = page.url.pathname;
		if (status === null) return;
		const missing = !status.anthropic_key_present || !status.immich_key_present;
		if (missing && route !== '/settings') {
			goto('/settings', { replaceState: true });
		}
	});

	let sourceBadge = $derived(
		status === null ? '' : status.source === 'keyring' ? 'keyring' : 'env'
	);
</script>

<div class="app">
	<nav>
		<a href="/" class="brand">Immich Curator</a>
		<a href="/curate/people">Curate by people</a>
		<a href="/settings">Settings</a>
		{#if sourceBadge}
			<span
				class="badge"
				class:env={sourceBadge === 'env'}
				title={sourceBadge === 'env'
					? 'Credentials are managed via environment variables on this deployment.'
					: 'Credentials are stored in the OS keyring.'}
			>
				source: {sourceBadge}
			</span>
		{/if}
	</nav>

	{#if statusError}
		<p class="status-error" role="alert">
			Could not reach the settings API: {statusError}
		</p>
	{/if}

	{@render children()}
</div>

<style>
	:global(body) {
		margin: 0;
		font-family:
			-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Oxygen, Ubuntu, Cantarell,
			'Helvetica Neue', sans-serif;
		color: #1a1a1a;
		background: #fafaf7;
	}

	:global(:root) {
		--accent: #3b82f6;
		--accent-strong: #2563eb;
		--border: #d4d4d0;
		--text-muted: #666;
		--danger: #b91c1c;
		--ok: #15803d;
	}

	.app {
		min-height: 100vh;
	}

	nav {
		display: flex;
		align-items: center;
		gap: 1rem;
		padding: 0.75rem 1.5rem;
		border-bottom: 1px solid var(--border);
		background: white;
	}

	nav a {
		text-decoration: none;
		color: #1a1a1a;
		font-size: 0.9rem;
	}
	nav a:hover {
		text-decoration: underline;
	}
	nav a.brand {
		font-weight: 600;
		margin-right: 1rem;
	}

	.badge {
		margin-left: auto;
		font-size: 0.75rem;
		padding: 0.15rem 0.5rem;
		border-radius: 999px;
		background: #e6f4ea;
		color: var(--ok);
		border: 1px solid #c8e6c9;
	}
	.badge.env {
		background: #fff8e1;
		color: #8a6d00;
		border-color: #ffecb3;
	}

	.status-error {
		max-width: 1200px;
		margin: 1rem auto 0;
		padding: 0.75rem 1rem;
		border-radius: 6px;
		background: #fee2e2;
		color: var(--danger);
		font-size: 0.9rem;
	}
</style>
