<script lang="ts">
	import type { CallUsageOut, RunDetail } from '$lib/api/types';
	import { getRunUsage } from '$lib/api/runs';

	// SPEC §10.1: editable title (defaults to brief.narrative_arc), a
	// subtitle with "n photos across m sections. Cost: $X." plus
	// people-mode "Targets: A, B. Scope: primary.", and the action bar.
	//
	// Action bar ships only Save (commit) for v0.1. "Re-generate
	// everything" requires the run-create endpoint to accept a 'rerun'
	// flag — landing in v0.2; the button is rendered disabled with a
	// title attribute so the affordance is visible-but-pending.
	let {
		run,
		albumSize,
		albumName = $bindable<string>(''),
		committing = false,
		commitError = null,
		committedAlbumId = null,
		onCommit
	}: {
		run: RunDetail;
		albumSize: number;
		albumName?: string;
		committing?: boolean;
		commitError?: string | null;
		committedAlbumId?: string | null;
		onCommit: () => void;
	} = $props();

	function dollars(cents: number): string {
		if (cents < 100) return `${cents}¢`;
		return `$${(cents / 100).toFixed(2)}`;
	}

	// M1 cost breakdown: lazy-load CallUsage rows when the user opens
	// the <details>. Loaded once per page-mount; if the user re-runs the
	// pipeline (which doesn't happen mid-page in v0.2), they'd need to
	// reload.
	let usage = $state<CallUsageOut[] | null>(null);
	let usageLoading = $state(false);
	let usageError = $state<string | null>(null);

	async function loadUsage() {
		if (usage !== null || usageLoading) return;
		usageLoading = true;
		usageError = null;
		try {
			usage = await getRunUsage(run.id);
		} catch (err) {
			usageError = err instanceof Error ? err.message : String(err);
		} finally {
			usageLoading = false;
		}
	}

	function totalTokens(u: CallUsageOut): number {
		return (
			u.input_tokens +
			u.output_tokens +
			u.cache_read_input_tokens +
			u.cache_creation_input_tokens
		);
	}

	const sectionsWithAlbum = $derived(
		new Set(
			(run.album ?? []).map((e) => e.sub_event_id)
		).size
	);

	const peopleSpec = $derived<{
		person_count: number;
		scope: string | null;
	} | null>(
		run.mode === 'people' && run.spec
			? {
				person_count:
					(run.spec.person_ids as string[] | undefined)?.length ?? 0,
				scope: (run.spec.scope as string | undefined) ?? null
			}
			: null
	);

	const targetLabels = $derived<string[]>(
		(run.brief?.subjects ?? []).slice(0, 6)
	);
</script>

<header class="run-header">
	<div class="title-row">
		<input
			type="text"
			class="title"
			placeholder="Album title"
			bind:value={albumName}
			aria-label="Album title"
		/>
		<div class="actions">
			<button
				type="button"
				class="primary"
				disabled={committing || albumSize === 0 || albumName.trim().length === 0}
				onclick={onCommit}
			>
				{#if committing}
					Saving…
				{:else if committedAlbumId}
					Update Immich album
				{:else}
					Save to Immich
				{/if}
			</button>
		</div>
	</div>

	<div class="subtitle">
		<strong>{albumSize}</strong>
		photo{albumSize === 1 ? '' : 's'}
		<span class="dot">·</span>
		<strong>{sectionsWithAlbum}</strong>
		section{sectionsWithAlbum === 1 ? '' : 's'}
		<span class="dot">·</span>
		<details class="cost-disclosure" ontoggle={loadUsage}>
			<summary title="Click for per-call breakdown">
				Cost {dollars(run.cost_cents)}
			</summary>
			<div class="cost-breakdown">
				{#if usageLoading}
					<p class="muted">Loading…</p>
				{:else if usageError}
					<p class="error" role="alert">Failed to load usage: {usageError}</p>
				{:else if usage && usage.length === 0}
					<p class="muted">No Anthropic calls recorded yet.</p>
				{:else if usage}
					<table>
						<thead>
							<tr>
								<th>Stage</th>
								<th>Sub-event</th>
								<th class="num">Input</th>
								<th class="num">Output</th>
								<th class="num">Cache R/W</th>
								<th class="num">Cost</th>
							</tr>
						</thead>
						<tbody>
							{#each usage as u (u.created_at + ':' + u.stage + ':' + u.sub_event_id)}
								<tr>
									<td>{u.stage}</td>
									<td>{u.sub_event_id ?? '—'}</td>
									<td class="num">{u.input_tokens.toLocaleString()}</td>
									<td class="num">{u.output_tokens.toLocaleString()}</td>
									<td class="num">
										{u.cache_read_input_tokens.toLocaleString()}
										/
										{u.cache_creation_input_tokens.toLocaleString()}
									</td>
									<td class="num">{dollars(u.cost_cents)}</td>
								</tr>
							{/each}
						</tbody>
					</table>
					<p class="muted">
						{usage.length} call{usage.length === 1 ? '' : 's'} ·
						{usage
							.reduce((acc, u) => acc + totalTokens(u), 0)
							.toLocaleString()}
						tokens total
					</p>
				{/if}
			</div>
		</details>
		{#if peopleSpec}
			<span class="dot">·</span>
			<span>
				{#if targetLabels.length > 0}
					Targets: {targetLabels.join(', ')}
				{:else}
					Targets: {peopleSpec.person_count} person{peopleSpec.person_count === 1 ? '' : 's'}
				{/if}
			</span>
			{#if peopleSpec.scope}
				<span class="dot">·</span>
				<span>Scope: {peopleSpec.scope}</span>
			{/if}
		{/if}
	</div>

	{#if run.brief?.narrative_arc}
		<p class="narrative">{run.brief.narrative_arc}</p>
	{/if}
	{#if run.intent}
		<p class="intent">Intent: <em>{run.intent}</em></p>
	{/if}

	{#if commitError}
		<p class="error" role="alert">{commitError}</p>
	{:else if committedAlbumId}
		<p class="info">
			Committed to Immich · album <code>{committedAlbumId}</code>. Edits below
			will update the same album when you click Save again.
		</p>
	{/if}
</header>

<style>
	.run-header {
		display: flex;
		flex-direction: column;
		gap: 0.6rem;
		padding-bottom: 1rem;
	}

	.title-row {
		display: flex;
		gap: 0.75rem;
		align-items: center;
		flex-wrap: wrap;
	}

	.title {
		flex: 1;
		min-width: 240px;
		font-size: 1.5rem;
		font-weight: 500;
		padding: 0.4rem 0.5rem;
		border: 1px solid transparent;
		border-radius: 6px;
		background: transparent;
	}
	.title:hover,
	.title:focus {
		border-color: var(--border, #d4d4d0);
		background: var(--bg, #fff);
		outline: none;
	}

	.actions {
		display: flex;
		gap: 0.5rem;
	}

	.primary {
		padding: 0.55rem 1rem;
		border: none;
		border-radius: 6px;
		background: var(--accent, #2563eb);
		color: #fff;
		font-size: 0.9rem;
		font-weight: 500;
		cursor: pointer;
	}
	.primary:disabled {
		opacity: 0.5;
		cursor: not-allowed;
	}

	.subtitle {
		margin: 0;
		font-size: 0.9rem;
		color: var(--text-muted, #555);
	}
	.subtitle strong {
		color: var(--text, inherit);
		font-weight: 500;
		font-variant-numeric: tabular-nums;
	}
	.dot {
		opacity: 0.5;
		margin: 0 0.1rem;
	}

	.narrative {
		margin: 0;
		font-size: 0.95rem;
		color: var(--text, inherit);
		line-height: 1.4;
	}

	.intent {
		margin: 0;
		font-size: 0.85rem;
		color: var(--text-muted, #666);
	}

	.error {
		margin: 0;
		padding: 0.6rem 0.75rem;
		border-radius: 6px;
		background: var(--danger-bg, #fee);
		color: var(--danger, #b91c1c);
		font-size: 0.85rem;
	}
	.info {
		margin: 0;
		padding: 0.5rem 0.75rem;
		border-radius: 6px;
		background: var(--bg-soft, #f6f6f3);
		color: var(--text-muted, #555);
		font-size: 0.85rem;
	}
	code {
		font-size: 0.78rem;
		background: var(--bg, #fff);
		padding: 0.1rem 0.3rem;
		border-radius: 3px;
	}

	.cost-disclosure {
		display: inline;
	}
	.cost-disclosure > summary {
		display: inline;
		cursor: pointer;
		list-style: none;
	}
	.cost-disclosure > summary::-webkit-details-marker {
		display: none;
	}
	.cost-disclosure > summary::after {
		content: ' ▾';
		font-size: 0.7rem;
		opacity: 0.6;
	}
	.cost-disclosure[open] > summary::after {
		content: ' ▴';
	}
	.cost-breakdown {
		margin-top: 0.5rem;
		padding: 0.6rem 0.75rem;
		background: var(--bg-soft, #f6f6f3);
		border-radius: 6px;
		font-size: 0.8rem;
	}
	.cost-breakdown table {
		width: 100%;
		border-collapse: collapse;
	}
	.cost-breakdown th,
	.cost-breakdown td {
		padding: 0.25rem 0.5rem;
		text-align: left;
		border-bottom: 1px solid var(--border, #d4d4d0);
	}
	.cost-breakdown th {
		font-weight: 500;
		color: var(--text-muted, #555);
	}
	.cost-breakdown .num {
		text-align: right;
		font-variant-numeric: tabular-nums;
	}
	.cost-breakdown .muted {
		margin: 0.5rem 0 0;
		color: var(--text-muted, #555);
		font-size: 0.8rem;
	}
</style>
