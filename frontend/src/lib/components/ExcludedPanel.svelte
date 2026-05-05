<script lang="ts">
	import type {
		ExcludedCountsOut,
		JudgmentOut,
		UserOverride
	} from '$lib/api/types';
	import FrameCard from './FrameCard.svelte';

	// Per SPEC §10.3: the bottom panel that builds trust by surfacing
	// what the curator left out, grouped by reason. Counts come from
	// the backend's typed AssemblyResult; the actual frames render from
	// the same judgments list that drives the album.
	//
	// Three groupings, each in its own collapsed <details>:
	//   * Runners-up + score-drops (model marked them but they didn't
	//     make the album allocation)
	//   * Constraint violators (hard drops regardless of score)
	//   * Synthetic D4 missing-timestamp drops
	//
	// User-overridden `include` rows that aren't in the album are NOT
	// shown here (they go in the album section instead). User-
	// overridden `exclude` on a model-included frame stays in the
	// album section dimmed — that's a SubEventSection concern.

	let {
		counts,
		judgments,
		albumAssetIds,
		onOverride
	}: {
		counts: ExcludedCountsOut;
		judgments: JudgmentOut[];
		albumAssetIds: Set<string>;
		onOverride: (assetId: string, override: UserOverride) => void;
	} = $props();

	// Frames the model rejected for "not strong enough" (suggested
	// `runner_up` or `exclude` without a constraint violation, AND not
	// in the album). User_override='include' force-promotes them out of
	// here — but in those cases the frame appears in the album above,
	// so we filter them out.
	const lowScorers = $derived<JudgmentOut[]>(
		judgments
			.filter(
				(j) =>
					j.sub_event_id !== null &&
					!j.violates_constraint &&
					(j.suggested_action === 'exclude' ||
						j.suggested_action === 'runner_up') &&
					!albumAssetIds.has(j.asset_id) &&
					j.user_override !== 'include'
			)
			.sort(
				(a, b) =>
					(b.album_inclusion_score ?? 0) - (a.album_inclusion_score ?? 0)
			)
	);

	const violators = $derived<JudgmentOut[]>(
		judgments.filter((j) => j.violates_constraint !== null)
	);

	const missingTimestamp = $derived<JudgmentOut[]>(
		judgments.filter(
			(j) =>
				j.sub_event_id === null && j.reason === 'missing_timestamp'
		)
	);

	const totalExcluded = $derived(
		counts.by_action +
			counts.by_violation +
			counts.by_score +
			counts.by_dedup +
			counts.missing_timestamp
	);
</script>

{#if totalExcluded > 0}
	<aside class="panel" aria-label="Excluded frames">
		<h2>Excluded ({totalExcluded})</h2>
		<p class="hint">
			Surfaced so you can override anything the curator dropped. Click
			<em>Keep</em> to pull a frame back into your album.
		</p>

		{#if lowScorers.length > 0}
			<details>
				<summary>
					<span>Runners-up &amp; low scorers</span>
					<span class="count">{lowScorers.length}</span>
				</summary>
				<div class="grid">
					{#each lowScorers as j (j.asset_id)}
						<FrameCard judgment={j} dimmed {onOverride} />
					{/each}
				</div>
			</details>
		{/if}

		{#if violators.length > 0}
			<details>
				<summary>
					<span>Constraint violators</span>
					<span class="count">{violators.length}</span>
				</summary>
				<p class="sub-hint">
					These frames break a constraint from the brief (scope, boolean,
					etc.). Overriding to <em>Keep</em> includes them anyway.
				</p>
				<div class="grid">
					{#each violators as j (j.asset_id)}
						<FrameCard judgment={j} dimmed {onOverride} />
					{/each}
				</div>
			</details>
		{/if}

		{#if missingTimestamp.length > 0}
			<details>
				<summary>
					<span>Frames without a timestamp</span>
					<span class="count">{missingTimestamp.length}</span>
				</summary>
				<p class="sub-hint">
					Dropped before Stage 2 because we couldn't place them in a
					timeline. Override to keep anyway — they'll land at the end
					of the album.
				</p>
				<div class="grid">
					{#each missingTimestamp as j (j.asset_id)}
						<FrameCard judgment={j} dimmed {onOverride} />
					{/each}
				</div>
			</details>
		{/if}
	</aside>
{/if}

<style>
	.panel {
		margin-top: 2rem;
		padding: 1.25rem;
		border-radius: 10px;
		background: var(--bg-soft, #f6f6f3);
	}
	h2 {
		margin: 0 0 0.4rem;
		font-size: 1rem;
		font-weight: 500;
	}
	.hint {
		margin: 0 0 1rem;
		font-size: 0.85rem;
		color: var(--text-muted, #666);
	}

	details {
		border-top: 1px solid var(--border, #d4d4d0);
		padding: 0.75rem 0;
	}
	details:first-of-type {
		border-top: none;
	}

	summary {
		cursor: pointer;
		display: flex;
		justify-content: space-between;
		align-items: center;
		font-size: 0.95rem;
		font-weight: 500;
	}
	summary .count {
		font-variant-numeric: tabular-nums;
		color: var(--text-muted, #888);
		font-weight: 400;
		font-size: 0.85rem;
	}

	.sub-hint {
		margin: 0.5rem 0 0.75rem;
		font-size: 0.8rem;
		color: var(--text-muted, #666);
	}

	.grid {
		display: grid;
		grid-template-columns: repeat(auto-fill, minmax(160px, 1fr));
		gap: 0.6rem;
		margin-top: 0.75rem;
	}
</style>
