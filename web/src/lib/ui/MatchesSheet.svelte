<script lang="ts">
	import { untrack } from 'svelte';
	import ServiceMark from '#lib/components/ServiceMark.svelte';
	import { SERVICE_NAME } from '#lib/format.ts';
	import { api, del, post, put } from '#lib/api.ts';
	import { app } from '#lib/state.svelte.ts';
	import type { ManualMatch, TrackInfo } from '#lib/types.ts';
	import Cover from './Cover.svelte';
	import Glyph from './Glyph.svelte';
	import HearButton from './HearButton.svelte';
	import Segmented from './Segmented.svelte';
	import Sheet from './Sheet.svelte';
	import SheetBar from './SheetBar.svelte';
	import { t } from './i18n.svelte.ts';
	import { mmss, ui } from './ui.svelte.ts';

	// Songs matched by hand: shared globally across all users and fades.
	// Anyone can inspect them, search for another version (when the service is connected), or remove one.
	let items = $state<ManualMatch[] | null>(null);
	let current = $state<ManualMatch | null>(null);
	let candidates = $state<TrackInfo[] | null>(null);
	let picking = $state(false);
	let link = $state('');
	let busy = $state(false);
	let scope = $state<'all' | 'mine'>('all');
	let query = $state('');

	$effect(() => {
		if (!ui.matchesOpen) return;
		untrack(() => {
			items = null;
			scope = 'all';
			query = '';
			if (!app.services.length) app.loadServices().catch(() => {});
			api<ManualMatch[]>('/api/matches')
				.then((r) => (items = r))
				.catch((e) => {
					items = [];
					ui.fail(e);
				});
		});
	});

	const hasOthers = $derived(!!items?.some((m) => !m.mine));
	const filtered = $derived.by(() => {
		const list = items ?? [];
		const q = query.trim().toLowerCase();
		return list.filter((m) => {
			if (scope === 'mine' && !m.mine) return false;
			if (!q) return true;
			const hay = `${m.origin.title} ${m.origin.artist} ${m.track.title} ${m.track.artist} ${SERVICE_NAME[m.service]} ${m.by ?? ''}`.toLowerCase();
			return hay.includes(q);
		});
	});
	const serviceConnected = $derived(!!current && app.services.some((s) => s.service === current!.service && s.connected));

	const path = (m: ManualMatch) => `/api/matches/${m.song_id}/${m.service}`;
	const meta = (x: TrackInfo) => [x.album, mmss(x.duration), x.explicit ? 'Explicit' : ''].filter(Boolean).join(' · ');

	let chooseSeq = 0;

	function show(m: ManualMatch | null) {
		chooseSeq++;
		current = m;
		picking = false;
		candidates = null;
		link = '';
	}

	async function choose() {
		const m = current;
		if (!m || busy) return;
		const seq = ++chooseSeq;
		picking = true;
		candidates = null;
		link = '';
		try {
			const found = await post<TrackInfo[]>(`${path(m)}/candidates`);
			if (seq === chooseSeq && current?.song_id === m.song_id && current?.service === m.service) candidates = found;
		} catch (e) {
			ui.fail(e);
			if (seq === chooseSeq && current?.song_id === m.song_id && current?.service === m.service) candidates = [];
		}
	}

	async function take(target: string) {
		const m = current;
		if (!m || busy) return;
		busy = true;
		try {
			const next = await put<ManualMatch>(path(m), { target });
			items = (items ?? []).map((x) => (x.song_id === m.song_id && x.service === m.service ? next : x));
			show(next);
			app.loadLines().catch(() => {});
			ui.issuesChanged++;
			ui.say(t('matches.changed', { title: next.origin.title }));
		} catch (e) {
			ui.fail(e);
		} finally {
			busy = false;
		}
	}

	function remove() {
		const m = current;
		if (!m) return;
		ui.ask = {
			title: t('matches.removeQ', { title: m.origin.title }),
			message: t('matches.removeMsg', { service: SERVICE_NAME[m.service] }),
			label: t('common.remove'),
			run: async () => {
				try {
					await del(path(m));
					items = (items ?? []).filter((x) => !(x.song_id === m.song_id && x.service === m.service));
					show(null);
					app.loadLines().catch(() => {});
					ui.issuesChanged++;
					ui.say(t('matches.removed', { title: m.origin.title }), 'trash');
				} catch (e) {
					ui.fail(e);
				}
			}
		};
	}
</script>

<Sheet bind:open={ui.matchesOpen} label={t('matches.title')} onclosed={() => show(null)}>
	{#snippet header()}
		{#if current}
			<SheetBar title={t('matches.one')} leading={{ label: t('common.back'), icon: 'chevronLeft', run: () => show(null) }} />
		{:else}
			<SheetBar title={t('matches.title')} leading={{ label: t('common.back'), icon: 'chevronLeft', run: () => (ui.matchesOpen = false) }} />
		{/if}
	{/snippet}
	<div class="wrap">
		{#if current}
			{@const m = current}
			<div class="origin">
				<span class="o-art">
					<Cover src={m.origin.artwork} seed={m.origin.id} size={88} track={m.origin} song={m.song_id} />
					<span class="o-hear"><HearButton track={m.origin} size={36} onArt /></span>
				</span>
				<div class="o-info">
					<p class="t-title3">{m.origin.title}</p>
					<p class="t-sub t-2">{m.origin.artist}</p>
					<p class="t-foot t-2 o-meta">{[meta(m.origin), m.fades ? t('n.inFades', { n: m.fades }) : ''].filter(Boolean).join(' · ')}</p>
					<p class="t-foot t-2 o-by">{m.mine ? t('matches.byYou') : m.by ? t('matches.byName', { name: m.by }) : t('matches.byOther')}</p>
				</div>
			</div>
			<p class="explain t-foot t-2">{t('matches.explain', { service: SERVICE_NAME[m.service] })}</p>

			<section class="section">
				<div class="section-head">
					<span class="caps head"><ServiceMark service={m.service} size={16} /> {SERVICE_NAME[m.service]}</span>
					{#if m.exact}<span class="tag good">{t('song.same')}</span>{:else}<span class="tag warn">{m.notes.join(', ') || t('song.other')}</span>{/if}
				</div>
				<div class="group">
					<div class="cell" style:--inset="72px">
						<HearButton track={m.track} size={44} />
						<span class="grow">
							<span class="clip b">{m.track.title}</span>
							<span class="t-foot t-2 clip b">{m.track.artist}{meta(m.track) ? ` · ${meta(m.track)}` : ''} · {m.version}</span>
						</span>
					</div>
					{#if !picking && m.can_edit !== false && serviceConnected}
						<button class="cell" onclick={choose}><Glyph name="refresh" size={20} weight={2} /><span class="grow tintc">{t('song.choose')}</span></button>
					{/if}
				</div>
				{#if picking}
					<div class="choose">
						{#if candidates === null}
							<p class="t-sub t-2 wait">{t('song.searching', { service: SERVICE_NAME[m.service] })}</p>
						{:else}
							<div class="group">
								{#each candidates as c (c.id)}
									<div class="cell" style:--inset="72px">
										<HearButton track={c} size={44} />
										<span class="grow">
											<span class="clip b">{c.title}</span>
											<span class="t-foot t-2 clip b">{c.artist}{meta(c) ? ` · ${meta(c)}` : ''}{c.version ? ` · ${c.version}` : ''}</span>
											{#if c.exact}<span class="tag good">{t('issue.exact')}</span>{:else if c.notes?.length}<span class="tag warn">{c.notes.join(', ')}</span>{/if}
										</span>
										<button class="gbtn glass lq take" disabled={busy} onclick={() => take(c.id)}>{t('song.take')}</button>
									</div>
								{:else}
									<div class="cell"><span class="grow t-2">{t('song.noOthers')}</span></div>
								{/each}
								<form class="cell" onsubmit={(e) => (e.preventDefault(), link.trim() && take(link.trim()))}>
									<Glyph name="link" size={20} weight={2} />
									<input class="grow in" bind:value={link} placeholder={t('issue.linkPh', { service: SERVICE_NAME[m.service] })} autocomplete="off" spellcheck="false" />
									<button class="gbtn glass lq take" disabled={busy || !link.trim()}>{t('song.take')}</button>
								</form>
							</div>
							<div class="choose-foot">
								<button class="text-btn" onclick={choose} disabled={busy}>{t('issue.searchAgain')}</button>
								<button class="text-btn" onclick={() => ((chooseSeq++), (picking = false))}>{t('common.cancel')}</button>
							</div>
						{/if}
					</div>
				{/if}
				<p class="section-foot">{serviceConnected ? t('matches.keepHint') : t('matches.connectToChange', { service: SERVICE_NAME[m.service] })}</p>
			</section>

			<div class="section">
				<div class="group">
					<button class="cell center" onclick={remove}><span class="grow danger">{t('matches.remove')}</span></button>
				</div>
			</div>
		{:else if items === null}
			<p class="wait t-sub t-2">{t('song.loading')}</p>
		{:else}
			<p class="intro t-sub t-2">{t('matches.intro')}</p>
			{#if items.length}
				{#if hasOthers || items.length > 5}
					<div class="controls">
						{#if hasOthers}
							<Segmented
								bind:value={scope}
								small
								label={t('matches.scope')}
								options={[
									{ value: 'all', label: t('common.all') },
									{ value: 'mine', label: t('fades.mine') }
								]}
							/>
						{/if}
						{#if items.length > 5}
							<label class="field">
								<Glyph name="search" size={16} weight={2.2} />
								<input type="search" bind:value={query} placeholder={t('matches.searchPh')} aria-label={t('matches.searchPh')} />
							</label>
						{/if}
					</div>
				{/if}
				{#if filtered.length}
					<div class="section">
						<ul class="group">
							{#each filtered as m (`${m.song_id}:${m.service}`)}
								<li>
									<button class="cell" style:--inset="74px" onclick={() => show(m)}>
										<Cover src={m.track.artwork ?? m.origin.artwork} seed={m.track.id} size={44} />
										<span class="grow">
											<span class="b clip">{m.origin.title}</span>
											<span class="b t-foot t-2 clip">{m.origin.artist}</span>
											<span class="t-foot t-2 on">
												<ServiceMark service={m.service} size={14} />
												<span class="clip">{m.track.title}{m.version !== 'Original' ? ` · ${m.version}` : ''}{!m.mine && m.by ? ` · ${t('matches.by', { name: m.by })}` : ''}</span>
											</span>
										</span>
										<span class="chev"><Glyph name="chevronRight" size={18} weight={2.4} /></span>
									</button>
								</li>
							{/each}
						</ul>
					</div>
				{:else}
					<p class="wait t-sub t-2">{t('matches.noMatch')}</p>
				{/if}
			{:else}
				<p class="wait t-sub t-2">{t('matches.empty')}</p>
			{/if}
		{/if}
	</div>
</Sheet>

<style>
	.wrap {
		padding: 8px 0 calc(var(--safe-bottom) + 40px);
	}
	.intro {
		padding: 0 20px 18px;
	}
	.controls {
		display: grid;
		gap: 10px;
		padding: 0 16px 18px;
	}
	.origin {
		display: flex;
		gap: 16px;
		align-items: center;
		padding: 8px 20px 12px;
	}
	.o-art {
		position: relative;
		flex: none;
	}
	.o-info {
		min-width: 0;
	}
	.o-hear {
		position: absolute;
		right: -8px;
		bottom: -8px;
	}
	.o-meta {
		margin-top: 4px;
	}
	.o-by {
		margin-top: 2px;
	}
	.explain {
		padding: 0 20px 22px;
	}
	.head {
		display: inline-flex;
		align-items: center;
		gap: 6px;
		padding: 0 !important;
	}
	.b {
		display: block;
	}
	.on {
		display: flex;
		align-items: center;
		gap: 5px;
		min-width: 0;
		margin-top: 1px;
	}
	.choose {
		margin-top: 10px;
	}
	.take {
		height: 34px;
		font-size: var(--f-sub);
	}
	.in {
		border: 0;
		outline: none;
		background: none;
		color: var(--label);
		font: inherit;
		min-width: 0;
	}
	.choose-foot {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 12px;
		margin: 4px 8px 0;
	}
	.wait {
		padding: 30px 24px;
		text-align: center;
	}
	.tag {
		margin-top: 3px;
	}
</style>
