<script lang="ts">
	import { page } from '$app/state';
	import { onDestroy, onMount } from 'svelte';
	import { commitRun, getRun, patchJudgment, streamRun } from '$lib/api/runs';
	import { ApiError } from '$lib/api/people';
	import type {
		JudgmentOut,
		ProgressEvent,
		RunDetail,
		UserOverride
	} from '$lib/api/types';
	import RunHeader from '$lib/components/RunHeader.svelte';
	import SubEventSection from '$lib/components/SubEventSection.svelte';
	import ExcludedPanel from '$lib/components/ExcludedPanel.svelte';

	// Per SPEC §10: a single page with header + sections + excluded
	// panel. While the run is still pipelining, we subscribe to the SSE
	// progress channel and re-fetch the full state on milestone events
	// (stage1_complete, stage2_progress, stage3_complete, done) — this
	// keeps the rendering path strict (always GET /runs/{id} → render),
	// which is much simpler than trying to merge progress events into
	// the in-memory store.

	const runId = $derived(Number(page.params.id));

	let run = $state<RunDetail | null>(null);
	let loadError = $state<string | null>(null);
	let loaded = $state(false);

	let albumName = $state('');
	let committing = $state(false);
	let commitError = $state<string | null>(null);
	let committedAlbumId = $state<string | null>(null);

	let progressMessage = $state<string | null>(null);

	let cleanupStream: (() => void) | null = null;

	const isLive = $derived(
		run !== null && (run.status === 'running' || run.status === 'pending')
	);

	// Album asset id set, used by the Excluded panel to filter rows
	// already shown in the album.
	const albumAssetIds = $derived<Set<string>>(
		new Set((run?.album ?? []).map((e) => e.asset_id))
	);

	// Map from asset_id → judgment for fast O(1) lookup in the section
	// renderer (avoids quadratic scans across N frames × M sections).
	const judgmentsByAsset = $derived<Map<string, JudgmentOut>>(
		new Map((run?.judgments ?? []).map((j) => [j.asset_id, j]))
	);

	// Per sub-event, the album entries belonging to it.
	const albumBySubEvent = $derived<Map<number, RunDetail['album']>>(
		(() => {
			const m = new Map<number, RunDetail['album']>();
			for (const entry of run?.album ?? []) {
				const list = m.get(entry.sub_event_id) ?? [];
				list.push(entry);
				m.set(entry.sub_event_id, list);
			}
			return m;
		})()
	);

	const failedSubEventIds = $derived<Set<number>>(
		new Set(run?.failed_sub_event_ids ?? [])
	);

	async function load() {
		loadError = null;
		try {
			run = await getRun(runId);
			if (!albumName && run.brief?.narrative_arc) {
				albumName = defaultAlbumTitle(run);
			}
			if (run.immich_album_id) {
				committedAlbumId = run.immich_album_id;
			}
		} catch (e) {
			loadError = e instanceof ApiError ? e.message : 'Failed to load run.';
		} finally {
			loaded = true;
		}
	}

	function defaultAlbumTitle(r: RunDetail): string {
		const arc = r.brief?.narrative_arc?.trim();
		if (arc) {
			// narrative_arc is 1-2 sentences — use the first phrase up to
			// the first sentence terminator as the title default.
			const first = arc.split(/[.!?]/)[0]?.trim();
			if (first && first.length <= 80) return first;
		}
		return `Run ${r.id}`;
	}

	function onProgress(event: ProgressEvent) {
		// Surface a progress hint above the page; reload the full run
		// state on milestones so derived data stays consistent.
		switch (event.type) {
			case 'stage1_started':
				progressMessage = 'Stage 1 — generating brief…';
				break;
			case 'stage1_complete':
				progressMessage = 'Brief generated. Ranking sections…';
				void load();
				break;
			case 'stage2_progress': {
				const completed = (event.payload as { completed?: number })?.completed;
				const total = (event.payload as { total?: number })?.total;
				if (typeof completed === 'number' && typeof total === 'number') {
					progressMessage = `Ranking section ${completed}/${total}`;
				}
				if (
					typeof completed === 'number' &&
					typeof total === 'number' &&
					completed === total
				) {
					void load();
				}
				break;
			}
			case 'stage3_complete':
				progressMessage = 'Assembling album…';
				void load();
				break;
			case 'done':
				progressMessage = null;
				void load();
				break;
			case 'failed':
				progressMessage = null;
				void load();
				break;
		}
	}

	async function handleOverride(assetId: string, override: UserOverride) {
		try {
			await patchJudgment(runId, assetId, override);
			// Local mutation — avoids an extra GET round-trip while still
			// reflecting the change in derived state. The next `load()`
			// (e.g. after commit) reconciles.
			if (run) {
				run = {
					...run,
					judgments: run.judgments.map((j) =>
						j.asset_id === assetId ? { ...j, user_override: override } : j
					)
				};
			}
		} catch (e) {
			loadError = e instanceof ApiError ? e.message : 'Override failed.';
		}
	}

	async function handleCommit() {
		if (!run) return;
		commitError = null;
		committing = true;
		try {
			const result = await commitRun(runId, albumName.trim() || `Run ${run.id}`);
			committedAlbumId = result.immich_album_id;
			// Refresh to pick up status='committed' + immich_album_id.
			await load();
		} catch (e) {
			commitError = e instanceof ApiError ? e.message : 'Commit failed.';
		} finally {
			committing = false;
		}
	}

	onMount(() => {
		void load().then(() => {
			if (run && (run.status === 'running' || run.status === 'pending')) {
				cleanupStream = streamRun(runId, onProgress);
			}
		});
	});

	// Re-subscribe if the run was static on first load but transitions
	// back to running (rare; defensive).
	$effect(() => {
		if (isLive && cleanupStream === null) {
			cleanupStream = streamRun(runId, onProgress);
		}
		if (!isLive && cleanupStream !== null) {
			cleanupStream();
			cleanupStream = null;
		}
	});

	onDestroy(() => {
		if (cleanupStream) cleanupStream();
	});
</script>

<svelte:head>
	<title>{run ? albumName || `Run ${run.id}` : `Run ${runId}`} — Immich Curator</title>
</svelte:head>

<div class="page">
	{#if !loaded}
		<p class="muted">Loading…</p>
	{:else if loadError}
		<p class="error" role="alert">{loadError}</p>
	{:else if run}
		<RunHeader
			{run}
			albumSize={run.album.length}
			bind:albumName
			{committing}
			{commitError}
			{committedAlbumId}
			onCommit={handleCommit}
		/>

		{#if isLive}
			<div class="progress-banner" role="status">
				<span class="spinner" aria-hidden="true"></span>
				{progressMessage ?? `Status: ${run.status}`}
			</div>
		{:else if run.status === 'failed'}
			<p class="error" role="alert">
				Run failed: {run.error ?? 'unknown error'}
			</p>
		{/if}

		{#if run.album.length === 0 && run.status === 'complete'}
			<p class="info">
				The curator returned no usable frames. Open the Excluded panel below
				to override individual judgments, or discard this run.
			</p>
		{/if}

		<div class="sections">
			{#each run.sub_events as se (se.id)}
				<SubEventSection
					subEvent={se}
					albumEntries={albumBySubEvent.get(se.id) ?? []}
					{judgmentsByAsset}
					isFailed={failedSubEventIds.has(se.id)}
					onOverride={handleOverride}
				/>
			{/each}
		</div>

		<ExcludedPanel
			counts={run.excluded_counts}
			judgments={run.judgments}
			{albumAssetIds}
			onOverride={handleOverride}
		/>
	{/if}
</div>

<style>
	.page {
		max-width: 1100px;
		margin: 0 auto;
		padding: 2rem 1.5rem 4rem;
	}

	.muted {
		color: var(--text-muted, #666);
	}
	.error {
		color: var(--danger, #b91c1c);
		padding: 0.6rem 0.75rem;
		background: var(--danger-bg, #fee);
		border-radius: 6px;
	}
	.info {
		padding: 0.6rem 0.75rem;
		background: var(--bg-soft, #f6f6f3);
		border-radius: 6px;
		color: var(--text-muted, #555);
	}

	.progress-banner {
		display: flex;
		align-items: center;
		gap: 0.6rem;
		padding: 0.6rem 0.75rem;
		background: var(--bg-soft, #f6f6f3);
		border-radius: 6px;
		font-size: 0.9rem;
		color: var(--text-muted, #555);
		margin: 1rem 0;
	}
	.spinner {
		width: 12px;
		height: 12px;
		border-radius: 50%;
		border: 2px solid var(--text-muted, #666);
		border-top-color: transparent;
		animation: spin 700ms linear infinite;
	}
	@keyframes spin {
		to {
			transform: rotate(360deg);
		}
	}

	.sections {
		margin-top: 1rem;
	}
</style>
