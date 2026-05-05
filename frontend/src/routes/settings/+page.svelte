<script lang="ts">
	import {
		getConfig,
		setAnthropic,
		setImmich,
		testConnection,
		getPromptDisclosure,
		type ConfigStatus,
		type TestResult,
		type PromptDisclosure
	} from '$lib/api/config';
	import { ApiError } from '$lib/api/people';

	// Settings page. Three vertical sections: Anthropic creds, Immich
	// creds, "what gets sent to Anthropic" disclosure (SPEC §13).
	//
	// Per D12: writes target keyring; on a headless deploy
	// (NoKeyringError → 503) the banner above tells the user to set
	// credentials via .env. The form remains visible and submittable
	// — the 503 surfaces as an inline error per section.

	let status = $state<ConfigStatus | null>(null);
	let test = $state<TestResult | null>(null);
	let disclosure = $state<PromptDisclosure | null>(null);

	let anthropicKey = $state('');
	let immichUrl = $state('');
	let immichKey = $state('');

	let savingAnthropic = $state(false);
	let savingImmich = $state(false);
	let testing = $state(false);

	let anthropicMsg = $state<{ kind: 'ok' | 'err'; text: string } | null>(null);
	let immichMsg = $state<{ kind: 'ok' | 'err'; text: string } | null>(null);

	async function loadAll() {
		try {
			status = await getConfig();
			immichUrl = status.immich_url;
		} catch (e) {
			anthropicMsg = {
				kind: 'err',
				text: e instanceof ApiError ? e.message : 'Failed to load settings.'
			};
		}
		try {
			disclosure = await getPromptDisclosure();
		} catch {
			// Disclosure is non-essential for the credentials flow — fail
			// quietly so a broken /disclosure doesn't gate the page.
		}
	}

	$effect(() => {
		loadAll();
	});

	async function saveAnthropic() {
		anthropicMsg = null;
		savingAnthropic = true;
		try {
			await setAnthropic(anthropicKey.trim());
			anthropicKey = '';
			anthropicMsg = { kind: 'ok', text: 'Saved.' };
			status = await getConfig();
		} catch (e) {
			anthropicMsg = {
				kind: 'err',
				text:
					e instanceof ApiError
						? e.status === 503
							? 'Cannot write — set this via .env on this deployment.'
							: e.message
						: 'Failed to save.'
			};
		} finally {
			savingAnthropic = false;
		}
	}

	async function saveImmich() {
		immichMsg = null;
		savingImmich = true;
		try {
			await setImmich(immichUrl.trim(), immichKey.trim());
			immichKey = '';
			immichMsg = { kind: 'ok', text: 'Saved.' };
			status = await getConfig();
		} catch (e) {
			immichMsg = {
				kind: 'err',
				text:
					e instanceof ApiError
						? e.status === 503
							? 'Cannot write — set this via .env on this deployment.'
							: e.message
						: 'Failed to save.'
			};
		} finally {
			savingImmich = false;
		}
	}

	async function runTest() {
		testing = true;
		try {
			test = await testConnection();
		} catch (e) {
			// Surface a coarse error; per-side errors come back inside the
			// response body when the endpoint reaches them.
			test = {
				anthropic: {
					ok: false,
					error: e instanceof ApiError ? e.message : 'request failed'
				},
				immich: {
					ok: false,
					error: e instanceof ApiError ? e.message : 'request failed',
					version: null
				}
			};
		} finally {
			testing = false;
		}
	}

	let envBanner = $derived(status?.source === 'env');
</script>

<svelte:head>
	<title>Settings — Immich Curator</title>
</svelte:head>

<main class="page">
	<header>
		<h1>Settings</h1>
		<p class="lead">
			Anthropic and Immich credentials are kept in the OS keyring on
			workstation deploys, and read from the environment in container
			deploys. The "what gets sent to Anthropic" panel below shows the
			most recent rendered prompt (post-anonymization) so you can audit
			exactly what crossed the wire.
		</p>
	</header>

	{#if envBanner}
		<div class="banner" role="note">
			Credentials on this deployment come from the environment (.env).
			Saves below will fail with 503 until the OS keyring is reachable —
			edit your <code>.env</code> file and restart the container instead.
		</div>
	{/if}

	<section class="card">
		<header class="card-h">
			<h2>Anthropic API</h2>
			<span class="status-dot" class:ok={status?.anthropic_key_present}>
				{status?.anthropic_key_present ? 'configured' : 'missing'}
			</span>
		</header>
		<label>
			API key
			<input
				type="password"
				autocomplete="off"
				placeholder={status?.anthropic_key_present ? '••••••••• (already set)' : 'sk-ant-...'}
				bind:value={anthropicKey}
			/>
		</label>
		<div class="actions">
			<button
				type="button"
				class="primary"
				disabled={savingAnthropic || anthropicKey.trim().length === 0}
				onclick={saveAnthropic}
			>
				{savingAnthropic ? 'Saving…' : 'Save'}
			</button>
		</div>
		{#if anthropicMsg}
			<p class="msg" class:err={anthropicMsg.kind === 'err'}>
				{anthropicMsg.text}
			</p>
		{/if}
		{#if test?.anthropic}
			<p class="msg" class:err={!test.anthropic.ok}>
				{#if test.anthropic.ok}
					Connection OK.
				{:else}
					{test.anthropic.error ?? 'Connection failed.'}
				{/if}
			</p>
		{/if}
	</section>

	<section class="card">
		<header class="card-h">
			<h2>Immich</h2>
			<span class="status-dot" class:ok={status?.immich_key_present}>
				{status?.immich_key_present ? 'configured' : 'missing'}
			</span>
		</header>
		<label>
			URL
			<input
				type="text"
				placeholder="http://immich:2283"
				bind:value={immichUrl}
			/>
		</label>
		<label>
			API key
			<input
				type="password"
				autocomplete="off"
				placeholder={status?.immich_key_present ? '••••••••• (already set)' : 'paste from Immich'}
				bind:value={immichKey}
			/>
		</label>
		<div class="actions">
			<button
				type="button"
				class="primary"
				disabled={savingImmich || immichUrl.trim().length === 0 || immichKey.trim().length === 0}
				onclick={saveImmich}
			>
				{savingImmich ? 'Saving…' : 'Save'}
			</button>
		</div>
		{#if immichMsg}
			<p class="msg" class:err={immichMsg.kind === 'err'}>
				{immichMsg.text}
			</p>
		{/if}
		{#if test?.immich}
			<p class="msg" class:err={!test.immich.ok}>
				{#if test.immich.ok}
					Connection OK — Immich {test.immich.version}.
				{:else}
					{test.immich.error ?? 'Connection failed.'}
				{/if}
			</p>
		{/if}
	</section>

	<section class="card test-card">
		<button type="button" class="primary" disabled={testing} onclick={runTest}>
			{testing ? 'Testing…' : 'Test connections'}
		</button>
		<p class="muted">
			Round-trips both APIs with whatever credentials are currently active.
			Useful after pasting a key — confirms the value works before kicking
			off a real run.
		</p>
	</section>

	<section class="card">
		<header class="card-h">
			<h2>What gets sent to Anthropic</h2>
		</header>
		<p class="muted">
			Per <a href="https://github.com/jsakkos/immich-curator/blob/master/docs/SPEC.md">SPEC §13</a>,
			this panel shows the most recent rendered prompt — after the
			privacy layer has substituted &ldquo;Person A / Person B&rdquo; for
			any real person UUIDs or names.
		</p>
		{#if disclosure === null}
			<p class="muted">Loading…</p>
		{:else if !disclosure.available}
			<p class="muted">
				No runs yet. This panel will populate the moment you generate
				your first album.
			</p>
		{:else}
			<dl class="meta">
				<dt>Stage</dt>
				<dd>{disclosure.stage}</dd>
				<dt>Prompt version</dt>
				<dd>{disclosure.prompt_version}</dd>
				<dt>Captured</dt>
				<dd>{disclosure.created_at}</dd>
			</dl>
			<h3>System</h3>
			<pre class="prompt">{disclosure.system_text}</pre>
			<h3>User (preview)</h3>
			<pre class="prompt">{disclosure.user_text_preview}</pre>
		{/if}
	</section>
</main>

<style>
	.page {
		max-width: 720px;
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
		margin: 0;
	}
	h3 {
		font-size: 0.85rem;
		font-weight: 500;
		margin: 1rem 0 0.4rem;
		color: var(--text-muted);
		text-transform: uppercase;
		letter-spacing: 0.04em;
	}

	.lead {
		color: var(--text-muted);
		max-width: 60ch;
		margin: 0;
	}

	.banner {
		padding: 0.75rem 1rem;
		border-radius: 6px;
		background: #fff8e1;
		border: 1px solid #ffecb3;
		color: #6f5500;
		font-size: 0.9rem;
		margin-bottom: 1rem;
	}
	.banner code {
		background: rgba(0, 0, 0, 0.05);
		padding: 0.05rem 0.25rem;
		border-radius: 3px;
	}

	.card {
		border: 1px solid var(--border);
		border-radius: 8px;
		padding: 1.25rem;
		margin-bottom: 1rem;
		background: white;
	}

	.card-h {
		display: flex;
		align-items: center;
		justify-content: space-between;
		margin-bottom: 1rem;
	}

	.status-dot {
		font-size: 0.75rem;
		padding: 0.15rem 0.5rem;
		border-radius: 999px;
		background: #fee2e2;
		color: var(--danger);
		border: 1px solid #fecaca;
	}
	.status-dot.ok {
		background: #e6f4ea;
		color: var(--ok);
		border-color: #c8e6c9;
	}

	label {
		display: flex;
		flex-direction: column;
		gap: 0.3rem;
		font-size: 0.85rem;
		margin-bottom: 0.75rem;
	}

	input {
		padding: 0.5rem 0.6rem;
		border-radius: 6px;
		border: 1px solid var(--border);
		font-family: inherit;
		font-size: 0.9rem;
	}

	.actions {
		display: flex;
		gap: 0.5rem;
	}

	button.primary {
		padding: 0.45rem 0.9rem;
		border: none;
		border-radius: 6px;
		background: var(--accent);
		color: white;
		font-weight: 500;
		cursor: pointer;
		font-size: 0.9rem;
	}
	button.primary:hover:not(:disabled) {
		background: var(--accent-strong);
	}
	button.primary:disabled {
		opacity: 0.5;
		cursor: not-allowed;
	}

	.msg {
		margin: 0.5rem 0 0;
		font-size: 0.85rem;
		color: var(--ok);
	}
	.msg.err {
		color: var(--danger);
	}

	.muted {
		color: var(--text-muted);
		font-size: 0.85rem;
		margin: 0.5rem 0 0;
	}

	.test-card {
		display: flex;
		flex-direction: column;
		gap: 0.4rem;
	}

	dl.meta {
		display: grid;
		grid-template-columns: max-content 1fr;
		gap: 0.3rem 1rem;
		font-size: 0.85rem;
		margin: 0;
	}
	dl.meta dt {
		color: var(--text-muted);
	}
	dl.meta dd {
		margin: 0;
	}

	pre.prompt {
		max-height: 280px;
		overflow: auto;
		background: #f6f6f0;
		border: 1px solid var(--border);
		border-radius: 6px;
		padding: 0.75rem;
		font-size: 0.78rem;
		white-space: pre-wrap;
		word-break: break-word;
		font-family:
			ui-monospace, SFMono-Regular, Consolas, 'Liberation Mono', Menlo, monospace;
	}
</style>
