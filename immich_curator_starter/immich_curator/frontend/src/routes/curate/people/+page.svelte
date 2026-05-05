<script lang="ts">
	import { goto } from '$app/navigation';
	import PersonPicker from '$lib/components/PersonPicker.svelte';
	import ScopeControls from '$lib/components/ScopeControls.svelte';
	import CandidatePreview from '$lib/components/CandidatePreview.svelte';
	import { createPeopleRun, ApiError } from '$lib/api/people';
	import { DEFAULT_SPEC, type PeopleSpec } from '$lib/api/types';

	// All state lives here — single source of truth for the spec, which
	// is what gets POSTed when the user hits Generate.
	let personIds = $state<string[]>([]);
	let booleanMode = $state(DEFAULT_SPEC.boolean);
	let scopeMode = $state(DEFAULT_SPEC.scope);
	let primaryThreshold = $state(DEFAULT_SPEC.primary_threshold);
	let startDate = $state<string | null>(null);
	let endDate = $state<string | null>(null);
	let intent = $state('');
	let narrative = $state(false);
	let dateOpen = $state(false);

	// Single-person specs force the boolean to OR_ANY server-side, but
	// hide the control client-side so we don't show meaningless options.
	let multiPerson = $derived(personIds.length >= 2);

	let spec = $derived<PeopleSpec>({
		person_ids: personIds,
		boolean: booleanMode,
		scope: scopeMode,
		primary_threshold: primaryThreshold,
		start_date: startDate,
		end_date: endDate
	});

	let submitting = $state(false);
	let submitError = $state<string | null>(null);

	async function generate() {
		if (personIds.length === 0) return;
		submitting = true;
		submitError = null;
		try {
			const res = await createPeopleRun({
				spec,
				intent: intent.trim() || null,
				narrative,
				cost_ceiling_cents: 200
			});
			await goto(`/runs/${res.run_id}`);
		} catch (e) {
			submitError = e instanceof ApiError ? e.message : 'Failed to start the run.';
		} finally {
			submitting = false;
		}
	}
</script>

<svelte:head>
	<title>People album — Immich Curator</title>
</svelte:head>

<div class="page">
	<header>
		<h1>Album from people</h1>
		<p class="lead">
			Pick one or more recognized people. We'll propose a curated album, you'll
			review, then it lands in Immich.
		</p>
	</header>

	<div class="layout">
		<section class="primary">
			<h2>People</h2>
			<PersonPicker bind:selected={personIds} max={10} />

			<h2>Filters</h2>
			<ScopeControls
				bind:boolean={booleanMode}
				bind:scope={scopeMode}
				bind:primaryThreshold
				{multiPerson}
			/>

			<details class="date-range" bind:open={dateOpen}>
				<summary>Date range {startDate || endDate ? '(active)' : '(all time)'}</summary>
				<div class="date-controls">
					<label>
						From
						<input type="date" bind:value={startDate} />
					</label>
					<label>
						To
						<input type="date" bind:value={endDate} />
					</label>
					{#if startDate || endDate}
						<button
							type="button"
							class="link"
							onclick={() => {
								startDate = null;
								endDate = null;
							}}
						>
							Clear
						</button>
					{/if}
				</div>
			</details>

			<h2>Intent <span class="optional">(optional)</span></h2>
			<textarea
				bind:value={intent}
				maxlength="500"
				rows="3"
				placeholder="e.g. focus on candid moments, prefer outdoor shots, one image per occasion"
			></textarea>
			<label class="narrative-toggle">
				<input type="checkbox" bind:checked={narrative} />
				Build a narrative (orders the album as a story; uses one extra LLM call)
			</label>
		</section>

		<aside class="sidebar">
			<h2>Preview</h2>
			<CandidatePreview {spec} />

			<button
				type="button"
				class="generate"
				disabled={personIds.length === 0 || submitting}
				onclick={generate}
			>
				{#if submitting}
					Starting…
				{:else}
					Generate album
				{/if}
			</button>

			{#if submitError}
				<p class="error" role="alert">{submitError}</p>
			{/if}
		</aside>
	</div>
</div>

<style>
	.page {
		max-width: 1200px;
		margin: 0 auto;
		padding: 2rem 1.5rem;
	}

	header {
		margin-bottom: 2rem;
	}

	h1 {
		font-size: 1.75rem;
		font-weight: 500;
		margin: 0 0 0.5rem;
	}
	h2 {
		font-size: 1rem;
		font-weight: 500;
		margin: 1.5rem 0 0.75rem;
	}
	h2:first-child {
		margin-top: 0;
	}

	.lead {
		color: var(--text-muted, #666);
		max-width: 60ch;
		margin: 0;
	}

	.layout {
		display: grid;
		grid-template-columns: minmax(0, 1fr) 320px;
		gap: 2rem;
		align-items: start;
	}
	@media (max-width: 900px) {
		.layout {
			grid-template-columns: 1fr;
		}
		.sidebar {
			position: static;
		}
	}

	.sidebar {
		position: sticky;
		top: 1rem;
		display: flex;
		flex-direction: column;
		gap: 1rem;
	}

	.optional {
		color: var(--text-muted, #666);
		font-weight: 400;
	}

	textarea {
		width: 100%;
		padding: 0.6rem;
		border-radius: 6px;
		border: 1px solid var(--border, #d4d4d0);
		font-family: inherit;
		resize: vertical;
	}

	.narrative-toggle {
		display: flex;
		align-items: center;
		gap: 0.5rem;
		font-size: 0.85rem;
		color: var(--text-muted, #666);
		margin-top: 0.75rem;
	}

	.date-range {
		margin: 1rem 0;
		font-size: 0.9rem;
	}
	.date-range summary {
		cursor: pointer;
		padding: 0.5rem 0;
	}
	.date-controls {
		display: flex;
		gap: 1rem;
		align-items: end;
		flex-wrap: wrap;
		margin-top: 0.5rem;
	}
	.date-controls label {
		display: flex;
		flex-direction: column;
		gap: 0.2rem;
		font-size: 0.85rem;
	}
	.date-controls input {
		padding: 0.4rem;
		border-radius: 6px;
		border: 1px solid var(--border, #d4d4d0);
	}

	.link {
		all: unset;
		cursor: pointer;
		color: var(--accent, #3b82f6);
		font-size: 0.85rem;
		text-decoration: underline;
	}

	.generate {
		all: unset;
		cursor: pointer;
		text-align: center;
		padding: 0.75rem 1rem;
		border-radius: 8px;
		background: var(--accent, #3b82f6);
		color: white;
		font-weight: 500;
		transition: background 120ms, opacity 120ms;
	}
	.generate:hover:not(:disabled) {
		background: var(--accent-strong, #2563eb);
	}
	.generate:disabled {
		opacity: 0.5;
		cursor: not-allowed;
	}

	.error {
		color: var(--danger, #b91c1c);
		font-size: 0.85rem;
		margin: 0;
	}
</style>
