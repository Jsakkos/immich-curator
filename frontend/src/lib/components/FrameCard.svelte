<script lang="ts">
	import type { JudgmentOut, UserOverride } from '$lib/api/types';
	import { thumbnailUrl } from '$lib/api/runs';

	// One frame in the review UI. Per SPEC §10.2: thumbnail + rank
	// (where applicable) + score pills + reason + per-frame action menu.
	// The card never makes its own API calls — overrides are emitted via
	// the `onOverride` callback so the parent (SubEventSection or
	// ExcludedPanel) can patch the backend and refresh in one place.

	let {
		judgment,
		rankInSection = null,
		dimmed = false,
		onOverride
	}: {
		judgment: JudgmentOut;
		rankInSection?: number | null;
		dimmed?: boolean;
		onOverride: (assetId: string, override: UserOverride) => void;
	} = $props();

	// Effective state for display. The model's verdict and the user's
	// override are both shown — the user can see "Claude said exclude;
	// I said include" without losing the audit trail.
	const effectiveAction = $derived<string>(
		judgment.user_override ?? judgment.suggested_action
	);
	const isOverridden = $derived(judgment.user_override !== null);

	function setOverride(value: UserOverride) {
		onOverride(judgment.asset_id, value);
	}
</script>

<article class="card" class:dimmed class:overridden={isOverridden}>
	<div class="thumb-wrap">
		<img
			src={thumbnailUrl(judgment.asset_id, 'thumbnail')}
			alt=""
			loading="lazy"
			class="thumb"
		/>
		{#if rankInSection !== null}
			<span class="rank" title="Rank within this section">#{rankInSection}</span>
		{/if}
		<span class="action-badge action-{effectiveAction}">
			{#if isOverridden}<span class="override-mark" title="User override">★</span>{/if}
			{effectiveAction.replace('_', ' ')}
		</span>
	</div>

	<div class="meta">
		{#if judgment.album_inclusion_score !== null}
			<div class="scores" aria-label="Stage 2 scores">
				<span class="pill" title="Composition">C {judgment.composition}</span>
				<span class="pill" title="Aesthetic">A {judgment.aesthetic}</span>
				<span class="pill" title="Subject quality">S {judgment.subject_quality}</span>
				<span class="pill score" title="Album inclusion score">
					Ai {judgment.album_inclusion_score}
				</span>
			</div>
		{/if}
		{#if judgment.violates_constraint}
			<p class="violation" title="Hard constraint violation">
				⚠ {judgment.violates_constraint}
			</p>
		{/if}
		{#if judgment.reason}
			<p class="reason">{judgment.reason}</p>
		{/if}
	</div>

	<div class="actions" role="group" aria-label="Frame actions">
		<button
			type="button"
			class="btn"
			class:active={effectiveAction === 'include'}
			onclick={() => setOverride(effectiveAction === 'include' ? null : 'include')}
		>
			Keep
		</button>
		<button
			type="button"
			class="btn"
			class:active={effectiveAction === 'exclude'}
			onclick={() => setOverride(effectiveAction === 'exclude' ? null : 'exclude')}
		>
			Remove
		</button>
		{#if isOverridden}
			<button
				type="button"
				class="btn revert"
				onclick={() => setOverride(null)}
				title="Use Claude's suggestion"
			>
				Revert
			</button>
		{/if}
	</div>
</article>

<style>
	.card {
		display: flex;
		flex-direction: column;
		gap: 0.5rem;
		padding: 0.5rem;
		border: 1px solid var(--border, #d4d4d0);
		border-radius: 8px;
		background: var(--bg, #fff);
		transition: opacity 150ms, border-color 150ms;
	}
	.card.dimmed {
		opacity: 0.55;
	}
	.card.overridden {
		border-color: var(--accent, #3b82f6);
	}

	.thumb-wrap {
		position: relative;
		aspect-ratio: 1;
		border-radius: 6px;
		overflow: hidden;
		background: var(--bg-secondary, #eee);
	}
	.thumb {
		width: 100%;
		height: 100%;
		object-fit: cover;
		display: block;
	}

	.rank {
		position: absolute;
		top: 0.4rem;
		left: 0.4rem;
		background: rgba(0, 0, 0, 0.7);
		color: #fff;
		font-size: 0.75rem;
		font-weight: 500;
		padding: 0.15rem 0.4rem;
		border-radius: 4px;
		font-variant-numeric: tabular-nums;
	}

	.action-badge {
		position: absolute;
		bottom: 0.4rem;
		right: 0.4rem;
		font-size: 0.7rem;
		font-weight: 500;
		padding: 0.15rem 0.4rem;
		border-radius: 4px;
		text-transform: uppercase;
		letter-spacing: 0.04em;
		color: #fff;
		display: inline-flex;
		gap: 0.2rem;
		align-items: center;
	}
	.action-include {
		background: #16a34a;
	}
	.action-runner_up {
		background: #ca8a04;
	}
	.action-exclude {
		background: #6b7280;
	}
	.override-mark {
		color: #fff;
	}

	.meta {
		display: flex;
		flex-direction: column;
		gap: 0.35rem;
		font-size: 0.8rem;
	}

	.scores {
		display: flex;
		flex-wrap: wrap;
		gap: 0.25rem;
	}
	.pill {
		font-size: 0.7rem;
		padding: 0.1rem 0.35rem;
		border-radius: 4px;
		background: var(--bg-soft, #f6f6f3);
		color: var(--text-muted, #555);
		font-variant-numeric: tabular-nums;
	}
	.pill.score {
		background: var(--accent-bg, #e6f1fb);
		color: var(--accent, #2563eb);
		font-weight: 500;
	}

	.reason {
		margin: 0;
		color: var(--text, inherit);
		font-size: 0.8rem;
		line-height: 1.35;
	}
	.violation {
		margin: 0;
		color: var(--danger, #b91c1c);
		font-size: 0.78rem;
		line-height: 1.35;
	}

	.actions {
		display: flex;
		gap: 0.35rem;
		flex-wrap: wrap;
	}
	.btn {
		flex: 1 1 auto;
		padding: 0.35rem 0.5rem;
		border: 1px solid var(--border, #d4d4d0);
		background: var(--bg, #fff);
		border-radius: 6px;
		font-size: 0.78rem;
		cursor: pointer;
		transition: background 120ms;
	}
	.btn:hover {
		background: var(--bg-hover, #f4f3ee);
	}
	.btn.active {
		background: var(--accent, #3b82f6);
		color: #fff;
		border-color: var(--accent, #3b82f6);
	}
	.btn.revert {
		flex: 0 1 auto;
		font-size: 0.7rem;
		color: var(--text-muted, #666);
	}
</style>
