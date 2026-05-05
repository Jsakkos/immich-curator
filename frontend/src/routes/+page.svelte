<script lang="ts">
	// Tiny landing page. Closes the literal-root 404 the first-run gate
	// would otherwise redirect through, and gives an authenticated
	// returning user a single click into the curate flow.
</script>

<svelte:head>
	<title>Immich Curator</title>
</svelte:head>

<main>
	<h1>Immich Curator</h1>
	<p class="lead">
		Pick a candidate set of photos, let the curator propose an album, review and
		commit to Immich.
	</p>

	<div class="actions">
		<a class="primary" href="/curate/people">Curate by people</a>
		<a class="secondary" href="/settings">Settings</a>
	</div>
</main>

<style>
	main {
		max-width: 720px;
		margin: 0 auto;
		padding: 4rem 1.5rem;
	}

	h1 {
		font-size: 2rem;
		font-weight: 500;
		margin: 0 0 0.5rem;
	}

	.lead {
		color: var(--text-muted);
		max-width: 60ch;
		margin: 0 0 2rem;
	}

	.actions {
		display: flex;
		gap: 0.75rem;
		flex-wrap: wrap;
	}

	.primary,
	.secondary {
		padding: 0.6rem 1.1rem;
		border-radius: 8px;
		text-decoration: none;
		font-weight: 500;
		font-size: 0.95rem;
	}
	.primary {
		background: var(--accent);
		color: white;
	}
	.primary:hover {
		background: var(--accent-strong);
	}
	.secondary {
		border: 1px solid var(--border);
		color: #1a1a1a;
		background: white;
	}
	.secondary:hover {
		background: #f3f3ee;
	}
</style>
