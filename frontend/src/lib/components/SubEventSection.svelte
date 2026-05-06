<script lang="ts">
	import type {
		AlbumEntryOut,
		JudgmentOut,
		SubEventOut,
		UserOverride
	} from '$lib/api/types';
	import FrameCard from './FrameCard.svelte';

	// One section in the review UI per SPEC §10.2: the assembler's
	// proposed picks for a single sub-event, in rank order. Frames the
	// model excluded land in the bottom Excluded panel rather than here,
	// so this component only renders `albumEntries` for its own
	// sub-event id.
	let {
		subEvent,
		albumEntries,
		judgmentsByAsset,
		onOverride
	}: {
		subEvent: SubEventOut;
		albumEntries: AlbumEntryOut[];
		judgmentsByAsset: Map<string, JudgmentOut>;
		onOverride: (assetId: string, override: UserOverride) => void;
	} = $props();

	// M2 / D16: ``failure_reason`` is set by the backend pipeline when a
	// sub-event explicitly couldn't be ranked (vs. being ranked but
	// having no kept frames). Reason-specific banner text helps the
	// user decide whether to retry or just review manually.
	const failureBanner = $derived<string | null>(
		(() => {
			switch (subEvent.failure_reason) {
				case 'stage2_retry_exhausted':
					return 'Section ranking unavailable — Stage 2 returned a malformed response twice. Review the captured frames manually below.';
				case 'cost_ceiling_during_stage2':
					return 'Section skipped — the run hit its per-run cost ceiling before this sub-event was processed. Raise the ceiling and re-run, or review manually below.';
				case null:
				case undefined:
					return null;
				default:
					return `Section ranking unavailable (${subEvent.failure_reason}). Review manually below.`;
			}
		})()
	);
	const isFailed = $derived(failureBanner !== null);

	function fmtRange(start: string, end: string): string {
		const s = new Date(start);
		const e = new Date(end);
		const sameDay = s.toDateString() === e.toDateString();
		const dateFmt: Intl.DateTimeFormatOptions = {
			month: 'short',
			day: 'numeric',
			year: 'numeric'
		};
		const timeFmt: Intl.DateTimeFormatOptions = {
			hour: 'numeric',
			minute: '2-digit'
		};
		if (sameDay) {
			return `${s.toLocaleDateString(undefined, dateFmt)} · ${s.toLocaleTimeString(
				undefined,
				timeFmt
			)} – ${e.toLocaleTimeString(undefined, timeFmt)}`;
		}
		return `${s.toLocaleDateString(undefined, dateFmt)} – ${e.toLocaleDateString(
			undefined,
			dateFmt
		)}`;
	}
</script>

<section class="section" aria-labelledby="se-{subEvent.id}-title">
	<header>
		<h2 id="se-{subEvent.id}-title">
			{#if subEvent.title}
				{subEvent.title}
			{:else}
				Section {subEvent.ordinal + 1}
			{/if}
		</h2>
		<p class="meta">
			<span>{fmtRange(subEvent.start_time, subEvent.end_time)}</span>
			<span class="dot">·</span>
			<span>{subEvent.asset_count} captured</span>
			<span class="dot">·</span>
			<span>{albumEntries.length} in album</span>
		</p>
		{#if subEvent.summary}
			<p class="summary">{subEvent.summary}</p>
		{/if}
	</header>

	{#if failureBanner}
		<p class="failed-note" role="alert">{failureBanner}</p>
	{/if}

	{#if albumEntries.length === 0 && !isFailed}
		<p class="empty">Nothing chosen from this section.</p>
	{:else}
		<div class="grid">
			{#each albumEntries as entry, i (entry.asset_id)}
				{@const j = judgmentsByAsset.get(entry.asset_id)}
				{#if j}
					<FrameCard
						judgment={j}
						rankInSection={i + 1}
						{onOverride}
					/>
				{/if}
			{/each}
		</div>
	{/if}
</section>

<style>
	.section {
		display: flex;
		flex-direction: column;
		gap: 0.75rem;
		padding: 1.25rem 0;
		border-top: 1px solid var(--border, #d4d4d0);
	}
	.section:first-of-type {
		border-top: none;
	}

	header h2 {
		margin: 0 0 0.25rem;
		font-size: 1.1rem;
		font-weight: 500;
	}

	.meta {
		display: flex;
		flex-wrap: wrap;
		gap: 0.4rem;
		margin: 0;
		font-size: 0.85rem;
		color: var(--text-muted, #666);
		font-variant-numeric: tabular-nums;
	}
	.dot {
		opacity: 0.5;
	}

	.summary {
		margin: 0.4rem 0 0;
		font-size: 0.9rem;
		color: var(--text-muted, #555);
		font-style: italic;
	}

	.grid {
		display: grid;
		grid-template-columns: repeat(auto-fill, minmax(180px, 1fr));
		gap: 0.75rem;
	}

	.empty {
		color: var(--text-muted, #888);
		font-size: 0.9rem;
		font-style: italic;
		margin: 0;
	}

	.failed-note {
		margin: 0;
		padding: 0.6rem 0.75rem;
		border-radius: 6px;
		background: var(--warn-bg, #fef3c7);
		color: var(--warn, #92400e);
		font-size: 0.85rem;
	}
</style>
