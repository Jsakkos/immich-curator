<script lang="ts">
	import { onMount } from 'svelte';
	import { listPeople, ApiError } from '$lib/api/people';
	import type { PersonCard } from '$lib/api/types';

	// Props: bound from the parent so the parent owns the selection
	// state and the picker is a controlled component.
	let {
		selected = $bindable<string[]>([]),
		max = 10
	}: { selected?: string[]; max?: number } = $props();

	let people = $state<PersonCard[]>([]);
	let loading = $state(true);
	let error = $state<string | null>(null);

	let search = $state('');
	let sort = $state<'count' | 'name' | 'recent'>('count');
	let includeUnnamed = $state(false);

	// Reload list when filters change. Tiny debounce on search since
	// it's a backend hit; sort/unnamed flip immediately.
	let searchTimer: ReturnType<typeof setTimeout> | null = null;
	$effect(() => {
		void search; void sort; void includeUnnamed;
		if (searchTimer) clearTimeout(searchTimer);
		searchTimer = setTimeout(() => {
			loadPeople();
		}, search ? 200 : 0);
	});

	async function loadPeople() {
		loading = true;
		error = null;
		try {
			const res = await listPeople({
				search: search || undefined,
				sort,
				includeUnnamed
			});
			people = res.people;
		} catch (e) {
			error = e instanceof ApiError ? e.message : 'Failed to load people.';
		} finally {
			loading = false;
		}
	}

	function toggle(id: string) {
		if (selected.includes(id)) {
			selected = selected.filter((s) => s !== id);
			return;
		}
		if (selected.length >= max) {
			error = `Maximum ${max} people per album.`;
			setTimeout(() => (error = null), 3000);
			return;
		}
		selected = [...selected, id];
	}

	onMount(loadPeople);
</script>

<div class="picker">
	<header class="controls">
		<input
			type="search"
			placeholder="Search names…"
			bind:value={search}
			class="search"
		/>
		<select bind:value={sort} class="sort">
			<option value="count">Most photos</option>
			<option value="name">Name (A–Z)</option>
			<option value="recent">Recently seen</option>
		</select>
		<label class="unnamed-toggle">
			<input type="checkbox" bind:checked={includeUnnamed} />
			Show unnamed
		</label>
	</header>

	{#if error}
		<div role="alert" class="error">{error}</div>
	{/if}

	{#if loading && people.length === 0}
		<div class="loading">Loading people…</div>
	{:else if people.length === 0}
		<div class="empty">
			No matching people. {#if !includeUnnamed}
				<button onclick={() => (includeUnnamed = true)}>
					Include unnamed clusters?
				</button>
			{/if}
		</div>
	{:else}
		<ul class="grid" role="listbox" aria-multiselectable="true" aria-label="People">
			{#each people as p (p.id)}
				{@const isSelected = selected.includes(p.id)}
				<li>
					<button
						type="button"
						class="card"
						class:selected={isSelected}
						role="option"
						aria-selected={isSelected}
						onclick={() => toggle(p.id)}
					>
						<img
							src={p.thumbnail_url}
							alt=""
							loading="lazy"
							class="face"
						/>
						<span class="name" class:unnamed={!p.is_named}>{p.name}</span>
					</button>
				</li>
			{/each}
		</ul>
	{/if}

	<footer class="status">
		{selected.length} selected · {people.length} shown
	</footer>
</div>

<style>
	.picker {
		display: flex;
		flex-direction: column;
		gap: 0.75rem;
	}

	.controls {
		display: flex;
		gap: 0.5rem;
		flex-wrap: wrap;
	}

	.search {
		flex: 1;
		min-width: 200px;
		padding: 0.5rem 0.75rem;
		border-radius: 6px;
		border: 1px solid var(--border, #d4d4d0);
		background: var(--bg, #fff);
	}

	.sort {
		padding: 0.5rem;
		border-radius: 6px;
		border: 1px solid var(--border, #d4d4d0);
		background: var(--bg, #fff);
	}

	.unnamed-toggle {
		display: flex;
		align-items: center;
		gap: 0.4rem;
		font-size: 0.875rem;
		color: var(--text-muted, #666);
	}

	.grid {
		list-style: none;
		padding: 0;
		margin: 0;
		display: grid;
		grid-template-columns: repeat(auto-fill, minmax(96px, 1fr));
		gap: 0.5rem;
		max-height: 480px;
		overflow-y: auto;
	}

	.card {
		all: unset;
		cursor: pointer;
		display: flex;
		flex-direction: column;
		align-items: center;
		gap: 0.4rem;
		padding: 0.5rem;
		border-radius: 8px;
		border: 2px solid transparent;
		transition: border-color 120ms, background 120ms;
		text-align: center;
	}
	.card:hover {
		background: var(--bg-hover, #f4f3ee);
	}
	.card.selected {
		border-color: var(--accent, #3b82f6);
		background: var(--accent-bg, #e6f1fb);
	}

	.face {
		width: 80px;
		height: 80px;
		object-fit: cover;
		border-radius: 50%;
		background: var(--bg-secondary, #eee);
	}

	.name {
		font-size: 0.85rem;
		max-width: 100%;
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
	}
	.name.unnamed {
		color: var(--text-muted, #888);
		font-style: italic;
	}

	.error {
		color: var(--danger, #b91c1c);
		font-size: 0.875rem;
		padding: 0.5rem;
		border-radius: 6px;
		background: var(--danger-bg, #fee);
	}

	.loading,
	.empty {
		padding: 2rem;
		text-align: center;
		color: var(--text-muted, #666);
	}

	.status {
		font-size: 0.85rem;
		color: var(--text-muted, #666);
	}
</style>
