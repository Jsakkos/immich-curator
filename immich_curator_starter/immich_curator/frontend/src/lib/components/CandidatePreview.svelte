<script lang="ts">
	import { previewPeople } from '$lib/api/people';
	import type { PeoplePreviewResponse, PeopleSpec } from '$lib/api/types';

	let { spec }: { spec: PeopleSpec } = $props();

	let preview = $state<PeoplePreviewResponse | null>(null);
	let loading = $state(false);
	let error = $state<string | null>(null);

	// Debounced preview refresh. Spec changes pour in fast as the user
	// toggles options; we run at most one in-flight + one queued.
	let timer: ReturnType<typeof setTimeout> | null = null;
	let inFlight = false;
	let queued: PeopleSpec | null = null;

	$effect(() => {
		// Track every field of spec so $effect re-runs on any change.
		const snap = JSON.stringify(spec);
		if (timer) clearTimeout(timer);
		timer = setTimeout(() => runPreview(JSON.parse(snap)), 250);
	});

	async function runPreview(s: PeopleSpec) {
		if (s.person_ids.length === 0) {
			preview = null;
			return;
		}
		if (inFlight) {
			queued = s;
			return;
		}
		inFlight = true;
		loading = true;
		error = null;
		try {
			preview = await previewPeople(s);
		} catch (e) {
			error = e instanceof Error ? e.message : 'Preview failed.';
			preview = null;
		} finally {
			inFlight = false;
			loading = false;
			if (queued) {
				const next = queued;
				queued = null;
				runPreview(next);
			}
		}
	}

	function dollars(cents: number): string {
		if (cents < 100) return `${cents}¢`;
		return `$${(cents / 100).toFixed(2)}`;
	}
</script>

<aside class="preview">
	{#if spec.person_ids.length === 0}
		<p class="empty">Pick at least one person to preview matches.</p>
	{:else if error}
		<p class="error" role="alert">{error}</p>
	{:else if !preview}
		<p class="empty">Loading preview…</p>
	{:else}
		<header>
			<div class="count" class:loading>
				<span class="number">{preview.candidate_count.toLocaleString()}</span>
				<span class="label">candidate{preview.candidate_count === 1 ? '' : 's'}</span>
			</div>
			<div class="cost" title="Estimated Anthropic API cost">
				~{dollars(preview.estimated_cost_cents)}
			</div>
		</header>

		{#if preview.sample_asset_ids.length > 0}
			<div class="strip" aria-label="Sample of matching photos">
				{#each preview.sample_asset_ids as id (id)}
					<img
						src={`/immich-proxy/api/assets/${id}/thumbnail?size=thumbnail`}
						alt=""
						loading="lazy"
					/>
				{/each}
			</div>
		{/if}

		{#if preview.dropped.strict_violation + preview.dropped.not_primary + preview.dropped.no_target > 0}
			<details class="dropped">
				<summary>
					{preview.dropped.strict_violation +
						preview.dropped.not_primary +
						preview.dropped.no_target} excluded by filters
				</summary>
				<ul>
					{#if preview.dropped.strict_violation > 0}
						<li>
							{preview.dropped.strict_violation} contained other recognized people
						</li>
					{/if}
					{#if preview.dropped.not_primary > 0}
						<li>
							{preview.dropped.not_primary} where the target wasn't a primary subject
						</li>
					{/if}
					{#if preview.dropped.no_target > 0}
						<li>
							{preview.dropped.no_target} where the target wasn't detected
						</li>
					{/if}
				</ul>
			</details>
		{/if}
	{/if}
</aside>

<style>
	.preview {
		border: 1px solid var(--border, #d4d4d0);
		border-radius: 8px;
		padding: 1rem;
		display: flex;
		flex-direction: column;
		gap: 0.75rem;
		min-height: 180px;
	}

	header {
		display: flex;
		justify-content: space-between;
		align-items: baseline;
	}

	.count {
		display: flex;
		align-items: baseline;
		gap: 0.4rem;
		transition: opacity 150ms;
	}
	.count.loading {
		opacity: 0.6;
	}

	.number {
		font-size: 1.75rem;
		font-weight: 500;
		font-variant-numeric: tabular-nums;
	}

	.label {
		color: var(--text-muted, #666);
		font-size: 0.9rem;
	}

	.cost {
		color: var(--text-muted, #666);
		font-size: 0.85rem;
		font-variant-numeric: tabular-nums;
	}

	.strip {
		display: grid;
		grid-template-columns: repeat(6, 1fr);
		gap: 0.25rem;
	}
	.strip img {
		width: 100%;
		aspect-ratio: 1;
		object-fit: cover;
		border-radius: 4px;
		background: var(--bg-secondary, #eee);
	}

	.dropped {
		font-size: 0.85rem;
		color: var(--text-muted, #666);
	}
	.dropped summary {
		cursor: pointer;
	}
	.dropped ul {
		margin: 0.5rem 0 0;
		padding-left: 1.25rem;
	}

	.empty,
	.error {
		color: var(--text-muted, #666);
		font-size: 0.9rem;
		margin: 0;
	}
	.error {
		color: var(--danger, #b91c1c);
	}
</style>
