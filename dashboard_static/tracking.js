// Guided editors share dashboard.js's draft and its validated save/restart flow.
let cachedTeams = null;
let teamChoicesLoading = false;

function renderCompetitionEditor(value) {
  const selected = new Set(value);
  const tracking = state.draft.tracking;
  return `<div class="competition-editor">${Object.keys(tracking.league_slug_map).map(id => `
    <label class="competition-choice"><input type="checkbox" data-competition="${escapeHtml(id)}" ${selected.has(Number(id)) ? 'checked' : ''}>
    <span>${escapeHtml(tracking.league_name_map[id] || `Competition ${id}`)}</span></label>`).join('')}</div>
    <p>Unchecked competitions are still checked for followed teams. With no followed teams, only checked competitions appear.</p>`;
}

function renderTeamEditor(teams) {
  return `<div class="team-editor">
    <label>Search cached teams<input type="search" data-team-search placeholder="Search by team name" autocomplete="off"></label>
    <div data-team-results class="team-results" aria-live="polite"></div>
    <p>Choices come from cached standings and identified team data. Names never link identities between providers.</p>
    <div class="followed-team-list">${teams.map((team, index) => `
      <div class="followed-team">
        <label>Team name<input data-team-index="${index}" data-team-field="name" value="${escapeHtml(team.name)}"></label>
        <label>ESPN team ID<input inputmode="numeric" data-team-index="${index}" data-team-field="espn_id" value="${escapeHtml(team.espn_id || '')}"></label>
        <label>API-Football team ID<input inputmode="numeric" data-team-index="${index}" data-team-field="api_football_id" value="${escapeHtml(team.api_football_id || '')}"></label>
        <p data-team-warning="${index}" class="team-warning">${escapeHtml(teamIdentityWarning(team))}</p>
        <button type="button" class="danger" data-remove-team="${index}">Remove team</button>
      </div>`).join('') || '<p class="empty-note">No followed teams. Full competition coverage still applies.</p>'}</div>
    <button type="button" class="secondary" data-add-team>Add team by provider ID</button>
  </div>`;
}

function teamIdentityWarning(team) {
  const missing = [];
  if (!team.espn_id) missing.push('ESPN');
  if (!team.api_football_id) missing.push('API-Football fallback');
  return missing.length ? `Missing ${missing.join(' and ')} ID: team-based coverage is unavailable from that provider. Full competition coverage still applies.` : '';
}

function refreshTeamResults() {
  const results = $('[data-team-results]');
  if (!results) return;
  if (cachedTeams === null) {
    results.textContent = 'Loading cached team choices…';
    return;
  }
  const query = $('[data-team-search]').value.trim().toLocaleLowerCase();
  const followed = state.draft.tracking.followed_teams;
  const matches = cachedTeams.map((team, index) => ({team, index})).filter(({team}) =>
    team.name.toLocaleLowerCase().includes(query) && !followed.some(selected =>
      (team.espn_id && selected.espn_id === team.espn_id) ||
      (team.api_football_id && selected.api_football_id === team.api_football_id)));
  results.innerHTML = matches.slice(0, 20).map(({team, index}) => `
    <button type="button" class="ghost" data-pick-team="${index}">${escapeHtml(team.name)}
    <span class="muted">${team.espn_id ? `ESPN ${escapeHtml(team.espn_id)}` : `API-Football ${escapeHtml(team.api_football_id)}`}</span></button>`).join('') ||
    '<p>No cached matches. Refresh football memory in the bot, or add verified provider IDs manually.</p>';
  results.querySelectorAll('[data-pick-team]').forEach(button => button.onclick = () => {
    followed.push(structuredClone(cachedTeams[Number(button.dataset.pickTeam)]));
    trackingDraftChanged(true);
  });
}

function trackingDraftChanged(render = false) {
  if (render) sectionFields(state.page);
  syncJson();
  setDirty();
}

function bindTrackingFields() {
  $$('[data-competition]').forEach(input => input.onchange = () => {
    const ids = state.draft.tracking.tracked_league_ids;
    const id = Number(input.dataset.competition);
    if (input.checked && !ids.includes(id)) ids.push(id);
    if (!input.checked) state.draft.tracking.tracked_league_ids = ids.filter(value => value !== id);
    trackingDraftChanged();
  });
  $$('[data-team-field]').forEach(input => input.oninput = () => {
    const index = Number(input.dataset.teamIndex);
    const field = input.dataset.teamField;
    const team = state.draft.tracking.followed_teams[index];
    team[field] = field === 'name' ? input.value : (input.value.trim() || null);
    $(`[data-team-warning="${index}"]`).textContent = teamIdentityWarning(team);
    trackingDraftChanged();
  });
  $$('[data-remove-team]').forEach(button => button.onclick = () => {
    state.draft.tracking.followed_teams.splice(Number(button.dataset.removeTeam), 1);
    trackingDraftChanged(true);
  });
  $$('[data-add-team]').forEach(button => button.onclick = () => {
    state.draft.tracking.followed_teams.push({name: '', espn_id: null, api_football_id: null});
    trackingDraftChanged(true);
  });
  const search = $('[data-team-search]');
  if (search) {
    search.oninput = refreshTeamResults;
    refreshTeamResults();
  }
}

async function loadTeamChoices() {
  if (teamChoicesLoading) return;
  teamChoicesLoading = true;
  try {
    const response = await api('/api/tracking/teams');
    cachedTeams = response.teams;
    refreshTeamResults();
  } catch (error) {
    const results = $('[data-team-results]');
    if (results) results.textContent = 'Cached teams could not be loaded. You can still enter verified provider IDs manually.';
    toast(error.message, true);
  } finally {
    teamChoicesLoading = false;
  }
}
