<script lang="ts">
	import type { PeopleBoolean, PeopleScope } from '$lib/api/types';

	let {
		boolean = $bindable<PeopleBoolean>('and_together'),
		scope = $bindable<PeopleScope>('inclusive'),
		primaryThreshold = $bindable<number>(0.05),
		multiPerson = false
	}: {
		boolean?: PeopleBoolean;
		scope?: PeopleScope;
		primaryThreshold?: number;
		multiPerson?: boolean;
	} = $props();

	// Boolean only matters when 2+ people are selected. The parent
	// passes multiPerson; we hide the boolean control when single-person.
	const booleanOptions: { value: PeopleBoolean; label: string; hint: string }[] = [
		{
			value: 'and_together',
			label: 'Together',
			hint: 'All selected people in the same frame'
		},
		{
			value: 'and_anywhere',
			label: 'Both featured',
			hint: 'Each person represented in the album, separately is fine'
		},
		{
			value: 'or_any',
			label: 'Any of them',
			hint: 'Any selected person may appear'
		}
	];

	const scopeOptions: { value: PeopleScope; label: string; hint: string }[] = [
		{
			value: 'inclusive',
			label: 'Inclusive',
			hint: 'Other people may be in frame'
		},
		{
			value: 'strict',
			label: 'Strict',
			hint: 'Only the selected people; no bystanders'
		},
		{
			value: 'primary',
			label: 'Primary subjects',
			hint: 'Selected people must be the focus, not background'
		}
	];
</script>

<fieldset class="group">
	<legend>Scope</legend>
	<div class="options">
		{#each scopeOptions as opt (opt.value)}
			<label class="radio" class:checked={scope === opt.value}>
				<input
					type="radio"
					name="scope"
					value={opt.value}
					bind:group={scope}
				/>
				<span class="label">{opt.label}</span>
				<span class="hint">{opt.hint}</span>
			</label>
		{/each}
	</div>

	{#if scope === 'primary'}
		<div class="threshold">
			<label for="threshold">
				Face area threshold:
				<output>{(primaryThreshold * 100).toFixed(0)}%</output>
			</label>
			<input
				id="threshold"
				type="range"
				min="2"
				max="20"
				step="1"
				value={primaryThreshold * 100}
				oninput={(e) => {
					primaryThreshold = Number((e.target as HTMLInputElement).value) / 100;
				}}
			/>
			<p class="threshold-hint">
				Smaller = looser (group shots count). Larger = stricter (portraits only).
			</p>
		</div>
	{/if}
</fieldset>

{#if multiPerson}
	<fieldset class="group">
		<legend>Combine</legend>
		<div class="options">
			{#each booleanOptions as opt (opt.value)}
				<label class="radio" class:checked={boolean === opt.value}>
					<input
						type="radio"
						name="boolean"
						value={opt.value}
						bind:group={boolean}
					/>
					<span class="label">{opt.label}</span>
					<span class="hint">{opt.hint}</span>
				</label>
			{/each}
		</div>
	</fieldset>
{/if}

<style>
	.group {
		border: 1px solid var(--border, #d4d4d0);
		border-radius: 8px;
		padding: 0.75rem 1rem 1rem;
		margin: 0;
	}

	legend {
		font-weight: 500;
		font-size: 0.9rem;
		padding: 0 0.5rem;
	}

	.options {
		display: grid;
		grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
		gap: 0.5rem;
		margin-top: 0.5rem;
	}

	.radio {
		display: flex;
		flex-direction: column;
		gap: 0.2rem;
		padding: 0.6rem 0.75rem;
		border-radius: 6px;
		border: 1px solid var(--border, #d4d4d0);
		cursor: pointer;
		transition: border-color 120ms, background 120ms;
	}
	.radio:hover {
		background: var(--bg-hover, #f4f3ee);
	}
	.radio.checked {
		border-color: var(--accent, #3b82f6);
		background: var(--accent-bg, #e6f1fb);
	}
	.radio input {
		display: none;
	}

	.label {
		font-weight: 500;
		font-size: 0.9rem;
	}
	.hint {
		font-size: 0.8rem;
		color: var(--text-muted, #666);
	}

	.threshold {
		margin-top: 1rem;
		display: flex;
		flex-direction: column;
		gap: 0.4rem;
	}
	.threshold label {
		font-size: 0.85rem;
		display: flex;
		justify-content: space-between;
	}
	.threshold output {
		font-variant-numeric: tabular-nums;
		color: var(--accent, #3b82f6);
		font-weight: 500;
	}
	.threshold-hint {
		font-size: 0.78rem;
		color: var(--text-muted, #666);
		margin: 0;
	}
</style>
