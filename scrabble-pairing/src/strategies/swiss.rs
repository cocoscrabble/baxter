//! Swiss pairing. Players are grouped by win count; within the top group we pick
//! the lowest-repeat, smallest-rating-distance opponents via blossom matching,
//! peel off that group, and repeat.

use std::collections::VecDeque;

use indexmap::IndexMap;

use crate::matching::max_weight_matching_pairs;
use crate::model::SwissConfig;
use crate::round_pairing::RoundPairing;
use crate::standings::{Pairing, Pairings, Player, Repeats};

use super::{pair_no_repeats_blossom, Ctx};

// Deterministic tie-break for the blossom matching. Equally-good pairings (same
// repeats, same total seed-distance) admit many max-weight matchings; perturbing
// each edge by a well-mixed per-edge value makes the maximum (almost surely)
// unique so the Python and Rust engines pick the same one. The primary objective
// is scaled up by WEIGHT_SCALE so the perturbation never overrides it; the
// per-edge value is a splitmix64 hash of the canonical (min, max) vertex pair,
// bit-for-bit identical to the Python engine's.
const TIEBREAK_MOD: u64 = 1 << 40;
const WEIGHT_SCALE: i128 = 1 << 52;

fn match_tiebreak(a: usize, b: usize) -> i128 {
    let mut x = ((a as u64) << 20) | (b as u64);
    x = (x ^ (x >> 30)).wrapping_mul(0xBF58476D1CE4E5B9);
    x = (x ^ (x >> 27)).wrapping_mul(0x94D049BB133111EB);
    x ^= x >> 31;
    (x % TIEBREAK_MOD) as i128
}

/// Bucket key for a player's score group: match points in halves, so a draw
/// lands a player between the win counts either side of it.
///
/// This must be the same quantity the standings are *ranked* by (`score`, i.e.
/// `wins + 0.5*ties`). Keying on `wins` instead — as the Google Sheets script
/// this was ported from does — puts a drawing player in a group that doesn't
/// match their rank: 2-0-2 and 3-1-0 are both 3 points and adjacent in the
/// standings, but split into different win groups, so the drawer gets paired a
/// full point down. It also makes groups non-contiguous in the standings, which
/// breaks the distance metric the matching weighs.
///
/// With no draws every score is a whole number, so the odd buckets are empty and
/// `compact` removes them — grouping is then identical to keying on wins.
fn points_key(p: &Player) -> usize {
    (p.score * 2.0).round().max(0.0) as usize
}

/// Score groups, highest first, each an ordered queue of players.
struct Groups {
    groups: VecDeque<VecDeque<Player>>,
}

impl Groups {
    fn from_standings(standings: &[Player]) -> Groups {
        let max_key = standings.iter().map(points_key).max().unwrap_or(0);
        let mut groups: VecDeque<VecDeque<Player>> =
            (0..=max_key).map(|_| VecDeque::new()).collect();
        for p in standings {
            groups[points_key(p)].push_back(p.clone());
        }
        let mut g = Groups { groups };
        g.compact();
        // Reverse so the highest-scoring group is at the front.
        g.groups = g.groups.drain(..).rev().collect();
        g.balance();
        g.compact();
        g
    }

    fn length(&self) -> usize {
        self.groups.len()
    }

    fn top(&self) -> &VecDeque<Player> {
        &self.groups[0]
    }

    fn bottom(&self) -> &VecDeque<Player> {
        &self.groups[self.groups.len() - 1]
    }

    fn compact(&mut self) {
        self.groups.retain(|g| !g.is_empty());
    }

    /// Pull a player up from the next group whenever a group has odd size.
    fn balance(&mut self) {
        for i in 0..self.groups.len().saturating_sub(1) {
            if !self.groups[i].len().is_multiple_of(2) {
                if let Some(fst) = self.groups[i + 1].pop_front() {
                    self.groups[i].push_back(fst);
                }
            }
        }
    }

    fn promote(&mut self, i: usize, j: usize) {
        if let Some(fst) = self.groups[j].pop_front() {
            self.groups[i].push_back(fst);
        }
    }

    /// Promote two players into group `i` from the groups just below it.
    fn promote2(&mut self, i: usize) {
        let j = i + 1;
        self.promote(i, j);
        if self.groups.get(j).map(|g| g.is_empty()).unwrap_or(true) {
            self.promote(i, j + 1);
        } else {
            self.promote(i, j);
        }
    }

    fn merge_bottom(&mut self) {
        if self.groups.len() == 1 {
            return;
        }
        let last = self.groups.pop_back().unwrap();
        self.groups.back_mut().unwrap().extend(last);
    }
}

/// A candidate opponent for an anchor player. Ordered by (repeats, distance,
/// name1, name2).
#[derive(PartialEq, Eq, PartialOrd, Ord)]
struct Candidate {
    repeats: i32,
    distance: i32,
    name1: String, // the opponent
    name2: String, // the anchor
}

/// Initial Swiss pairing: top half vs bottom half (1 vs h+1, 2 vs h+2, …).
fn pair_swiss_initial(standings: &[Player]) -> Pairings {
    let mut out = Pairings::new();
    let half = standings.len() / 2;
    for i in 0..half {
        out.add(standings[i].clone(), standings[i + half].clone());
    }
    out
}

/// For each player in the top group, the sorted list of acceptable opponents
/// (those met fewer than `nrep` times).
fn pair_swiss_top(groups: &Groups, repeats: &Repeats, nrep: i32) -> Vec<Vec<Candidate>> {
    let top = groups.top();
    let len = top.len();
    let mut candidates: Vec<Vec<Candidate>> = (0..len).map(|_| Vec::new()).collect();
    for i in 0..len {
        for j in 0..len {
            if i == j {
                continue;
            }
            let reps = repeats.get(&Pairing::new(top[i].clone(), top[j].clone()));
            if reps < nrep {
                candidates[i].push(Candidate {
                    repeats: reps,
                    distance: (i as i32 - j as i32).abs(),
                    name1: top[j].name.clone(),
                    name2: top[i].name.clone(),
                });
            }
        }
    }
    for c in candidates.iter_mut() {
        c.sort();
    }
    candidates
}

/// Match the top-group anchors to opponents via blossom, minimizing repeats and
/// rating distance. Returns the matched (name1, name2) pairs.
fn pair_candidates(bracket: &[Vec<Candidate>], cfg: &SwissConfig) -> Vec<(String, String)> {
    // Anchor name -> node index (the anchor of bracket[i] is its candidates'
    // shared `name2`). Every node references anchors only.
    let mut names: IndexMap<String, usize> = IndexMap::new();
    let mut inames: Vec<String> = Vec::with_capacity(bracket.len());
    for (i, player_candidates) in bracket.iter().enumerate() {
        let name = player_candidates[0].name2.clone();
        names.insert(name.clone(), i);
        inames.push(name);
    }

    // Dedupe symmetric edges (each pair appears from both anchors) so the graph
    // stays simple (no parallel edges). Keep first-seen order for deterministic
    // matching.
    let mut seen: IndexMap<(usize, usize), i128> = IndexMap::new();
    for player_candidates in bracket {
        for c in player_candidates {
            if c.distance < cfg.max_distance {
                let v1 = names[&c.name1];
                let v2 = names[&c.name2];
                let key = if v1 <= v2 { (v1, v2) } else { (v2, v1) };
                let weight = WEIGHT_SCALE
                    * -(cfg.swiss_weight as i128 * c.repeats as i128 + c.distance as i128)
                    + match_tiebreak(key.0, key.1);
                seen.entry(key).or_insert(weight);
            }
        }
    }
    let edges: Vec<(usize, usize, i128)> = seen.into_iter().map(|((a, b), w)| (a, b, w)).collect();

    max_weight_matching_pairs(bracket.len(), &edges)
        .into_iter()
        .map(|(v1, v2)| (inames[v1].clone(), inames[v2].clone()))
        .collect()
}

/// Core Swiss pairing for a list of players (already in standings order).
fn pair_swiss_players(players: &[Player], repeats: &Repeats, cfg: &SwissConfig) -> Pairings {
    let by_name: IndexMap<String, Player> = players
        .iter()
        .map(|p| (p.name.clone(), p.clone()))
        .collect();
    let mut groups = Groups::from_standings(players);
    let mut nrep = 1;
    // Termination guard: once nrep exceeds the field size, raising it further
    // can't unlock more edges.
    let max_nrep = players.len() as i32 + 1;
    let mut paired: Vec<Vec<(String, String)>> = Vec::new();

    // Don't leave too small a bottom group.
    if groups.length() > 1 {
        while groups.bottom().len() < 6 {
            groups.merge_bottom();
            if groups.length() <= 1 {
                break;
            }
        }
    }

    while groups.length() > 0 {
        if nrep > max_nrep {
            break;
        }
        let candidates = pair_swiss_top(&groups, repeats, nrep);
        if candidates.iter().any(|x| x.is_empty()) {
            if groups.length() == 1 {
                nrep += 1;
                continue;
            }
            groups.compact();
            groups.promote2(0);
            groups.compact();
            if groups.length() == 1 {
                nrep += 1;
                continue;
            }
            // Fall through to re-loop with the promoted top group at the same nrep.
        } else {
            let pairs = pair_candidates(&candidates, cfg);
            groups.compact();
            if pairs.is_empty() || pairs.len() != candidates.len() / 2 {
                // Couldn't fully pair the top group at this repeat limit.
                nrep += 1;
                continue;
            }
            groups.groups.pop_front();
            paired.push(pairs);
            nrep = 1;
            // Each score group gets to start from the strictest repeat limit.
            // `nrep` is raised only to get a *particular* group paired; carrying
            // that relaxation forward lets one hard group at the top authorize
            // rematches all the way down the field — and worse, a later group
            // whose members have already met then looks pairable, so the code
            // never tries promoting players up to avoid the rematch.
            if groups.length() == 0 {
                break;
            }
        }
    }

    let mut out = Pairings::new();
    for group in &paired {
        for (name1, name2) in group {
            out.add(by_name[name1].clone(), by_name[name2].clone());
        }
    }
    out
}

pub fn pair_swiss(ctx: &mut Ctx, rp: &RoundPairing) -> Pairings {
    if rp.start_round < 1 {
        let seeding = ctx.standings(0);
        return pair_swiss_initial(&seeding);
    }
    let players = ctx.standings(rp.start_round);
    pair_swiss_players(&players, ctx.repeats, ctx.swiss_config)
}

/// Swiss pairing with a hard no-repeat constraint.
///
/// Unlike regular Swiss, this considers the full field at once.  Win-group
/// distance is the primary cost and standings distance is secondary; blossom
/// matching then finds the best perfect matching using only opponents who have
/// not met.  Keeping the constraint in the edge set means it can never be
/// silently relaxed.
pub fn pair_swiss_no_repeats(ctx: &mut Ctx, rp: &RoundPairing) -> Result<Pairings, String> {
    if rp.start_round < 1 {
        return Ok(pair_swiss_initial(&ctx.standings(0)));
    }

    let players = ctx.standings(rp.start_round);
    let n = players.len();
    if !n.is_multiple_of(2) {
        return Err(format!(
            "round {} has an odd no-repeat Swiss field after bye assignment",
            rp.round
        ));
    }
    let mut edges: Vec<(usize, usize, i128)> = Vec::new();
    for i in 0..n {
        for j in (i + 1)..n {
            if ctx
                .repeats
                .get(&Pairing::new(players[i].clone(), players[j].clone()))
                > 0
            {
                continue;
            }
            let win_distance = (players[i].wins - players[j].wins).abs() as i128;
            let standings_distance = (j - i) as i128;
            // One win group must dominate every possible standings distance.
            let cost = (n as i128 + 1) * win_distance + standings_distance;
            let weight = -WEIGHT_SCALE * cost + match_tiebreak(i, j);
            edges.push((i, j, weight));
        }
    }

    let pairs = max_weight_matching_pairs(n, &edges);
    if pairs.len() != n / 2 {
        return Err(format!(
            "round {} has no repeat-free Swiss pairing for the remaining field",
            rp.round
        ));
    }

    let mut out = Pairings::new();
    for (i, j) in pairs {
        out.add(players[i].clone(), players[j].clone());
    }
    Ok(out)
}

/// Swiss pairing that minimizes repeats across the entire field.
///
/// The number of repeated games is the primary matching cost, so a repeat-free
/// perfect matching always wins when one exists. Prior meetings (avoiding a
/// third meeting before a second), win-group distance, and standings distance
/// are successive tiebreaks. This differs deliberately from legacy `Swiss`,
/// which pairs one win group at a time and can therefore repeat even when a
/// full-field no-repeat matching exists.
pub fn pair_swiss_min_repeats(ctx: &mut Ctx, rp: &RoundPairing) -> Result<Pairings, String> {
    if rp.start_round < 1 {
        return Ok(pair_swiss_initial(&ctx.standings(0)));
    }

    let players = ctx.standings(rp.start_round);
    let n = players.len();
    if !n.is_multiple_of(2) {
        return Err(format!(
            "round {} has an odd minimal-repeat Swiss field after bye assignment",
            rp.round
        ));
    }

    let min_wins = players.iter().map(|player| player.wins).min().unwrap_or(0);
    let max_wins = players.iter().map(|player| player.wins).max().unwrap_or(0);
    let max_win_distance = (max_wins - min_wins) as i128;
    let pairs_per_round = n as i128 / 2;
    let max_standings_distance = n.saturating_sub(1) as i128;
    let win_distance_scale = pairs_per_round * max_standings_distance + 1;
    let max_secondary_per_pair = win_distance_scale * max_win_distance + max_standings_distance;
    let max_secondary_total = pairs_per_round * max_secondary_per_pair;
    let prior_meetings_scale = max_secondary_total + 1;
    let max_prior_meetings = rp.start_round.max(0) as i128;
    let max_lower_cost_total =
        pairs_per_round * (prior_meetings_scale * max_prior_meetings + max_secondary_per_pair);
    let repeated_game_scale = max_lower_cost_total + 1;

    let mut edges: Vec<(usize, usize, i128)> = Vec::new();
    for i in 0..n {
        for j in (i + 1)..n {
            let prior_meetings = ctx
                .repeats
                .get(&Pairing::new(players[i].clone(), players[j].clone()))
                as i128;
            let win_distance = (players[i].wins - players[j].wins).abs() as i128;
            let standings_distance = (j - i) as i128;
            let secondary_cost = win_distance_scale * win_distance + standings_distance;
            let repeated_game = i128::from(prior_meetings > 0);
            let cost = repeated_game_scale * repeated_game
                + prior_meetings_scale * prior_meetings
                + secondary_cost;
            let weight = -WEIGHT_SCALE * cost + match_tiebreak(i, j);
            edges.push((i, j, weight));
        }
    }

    let pairs = max_weight_matching_pairs(n, &edges);
    if pairs.len() != n / 2 {
        return Err(format!(
            "round {} has no complete minimal-repeat Swiss pairing",
            rp.round
        ));
    }

    let mut out = Pairings::new();
    for (i, j) in pairs {
        out.add(players[i].clone(), players[j].clone());
    }
    Ok(out)
}

/// How a split Swiss weighs repeats against score groups.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum SplitRepeats {
    /// Score groups first; within them a repeat costs `swiss_weight` per
    /// earlier meeting, in the split's own units — the Sheets script's Swiss
    /// weighting (`swiss_weight * repeats + distance`). Discouraged, never
    /// refused.
    Allowed,
    /// No repeats at all; an error if the field cannot be paired without one.
    Forbidden,
    /// Fewest repeats first, then score groups.
    Minimal,
}

/// Split Swiss: each score group's top half plays its bottom half — in a group
/// of eight, 1-5, 2-6, 3-7, 4-8 — the usual Swiss (FIDE's Dutch system), where
/// `Swiss` pairs the nearest opponent instead (1-2, 3-4).
///
/// Paired as one matching over the whole field, with each cost dominating the
/// ones after it. `SplitRepeats` orders the first ones: score-group distance
/// with repeats weighed against the split, or repeats then score-group
/// distance, or no repeat edges at all. Repeats are a repeated game, then prior meetings (a third meeting is
/// worse than a second). Last comes the split: within a group, first a game
/// inside one half (the Dutch system reorders the bottom half before it swaps
/// anyone across), then how far the two players' gap is from half the group.
/// A game across groups (a player floated to even a group out) costs its
/// standings distance, so a floater heads the next group's split.
pub fn pair_split_swiss(
    ctx: &mut Ctx,
    rp: &RoundPairing,
    mode: SplitRepeats,
) -> Result<Pairings, String> {
    if rp.start_round < 1 {
        return Ok(pair_swiss_initial(&ctx.standings(0)));
    }
    let players = ctx.standings(rp.start_round);
    if !players.len().is_multiple_of(2) {
        return Err(format!(
            "round {} has an odd split Swiss field after bye assignment",
            rp.round
        ));
    }
    let weight = ctx.swiss_config.swiss_weight as i128;
    pair_split_swiss_players(&players, ctx.repeats, mode, weight).ok_or_else(|| match mode {
        SplitRepeats::Forbidden => {
            format!("round {} has no repeat-free split Swiss pairing", rp.round)
        }
        _ => format!("round {} has no complete split Swiss pairing", rp.round),
    })
}

fn pair_split_swiss_players(
    players: &[Player],
    repeats: &Repeats,
    mode: SplitRepeats,
    repeat_weight: i128,
) -> Option<Pairings> {
    let n = players.len();
    // Each player's place in their score group, and that group's size.
    let mut place = vec![0usize; n];
    let mut group_size = vec![0usize; n];
    let mut start = 0;
    while start < n {
        let key = points_key(&players[start]);
        let end = (start..n)
            .find(|&k| points_key(&players[k]) != key)
            .unwrap_or(n);
        for k in start..end {
            place[k] = k - start;
            group_size[k] = end - start;
        }
        start = end;
    }

    // Each candidate game's costs, most important first.
    let mut candidates: Vec<(usize, usize, [i128; 4])> = Vec::new();
    for i in 0..n {
        for j in (i + 1)..n {
            let meetings =
                repeats.get(&Pairing::new(players[i].clone(), players[j].clone())) as i128;
            if meetings > 0 && mode == SplitRepeats::Forbidden {
                continue;
            }
            let (pi, pj) = (points_key(&players[i]), points_key(&players[j]));
            let group = pi.abs_diff(pj) as i128;
            let split = if pi == pj {
                let half = group_size[i] / 2;
                let same_half = (place[i] < half) == (place[j] < half);
                n as i128 * i128::from(same_half)
                    + ((place[j] - place[i]) as i128 - half as i128).abs()
            } else {
                (j - i) as i128
            };
            let repeated = i128::from(meetings > 0);
            let costs = match mode {
                SplitRepeats::Allowed => [group, 0, 0, repeat_weight * meetings + split],
                SplitRepeats::Forbidden => [group, 0, 0, split],
                SplitRepeats::Minimal => [repeated, meetings, group, split],
            };
            candidates.push((i, j, costs));
        }
    }

    // Weight each cost by more than the most every cost below it can add up
    // to over a whole round, so a lower cost never outweighs a higher one.
    let pairs_per_round = n as i128 / 2;
    let mut scales = [0i128; 4];
    let mut scale = 1i128;
    for tier in (0..4).rev() {
        scales[tier] = scale;
        let max = candidates.iter().map(|c| c.2[tier]).max().unwrap_or(0);
        scale *= pairs_per_round * max + 1;
    }
    let edges: Vec<(usize, usize, i128)> = candidates
        .iter()
        .map(|&(i, j, costs)| {
            let cost: i128 = costs.iter().zip(scales).map(|(c, s)| c * s).sum();
            (i, j, -WEIGHT_SCALE * cost + match_tiebreak(i, j))
        })
        .collect();

    let pairs = max_weight_matching_pairs(n, &edges);
    if pairs.len() != n / 2 {
        return None;
    }
    let mut out = Pairings::new();
    for (i, j) in pairs {
        out.add(players[i].clone(), players[j].clone());
    }
    Some(out)
}

/// Top `spr_split` players paired Swiss; the rest paired RandomNoRepeats.
pub fn pair_swiss_plus_random(ctx: &mut Ctx, rp: &RoundPairing) -> Pairings {
    if rp.start_round < 1 {
        let seeding = ctx.standings(0);
        return pair_swiss_initial(&seeding);
    }
    let players = ctx.standings(rp.start_round);
    let split = ctx.swiss_config.spr_split.min(players.len());
    let swiss_players = &players[..split];
    let rand_players = &players[split..];
    let swiss_pairings = pair_swiss_players(swiss_players, ctx.repeats, ctx.swiss_config);
    let random_pairings = pair_no_repeats_blossom(rand_players, ctx.repeats, ctx.rng);
    let mut out = Pairings::new();
    out.pairings.extend(swiss_pairings.pairings);
    out.pairings.extend(random_pairings.pairings);
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn player(name: &str, score: f64) -> Player {
        let mut p = Player::new(name);
        p.wins = score as i32;
        p.score = score;
        p
    }

    fn met(repeats: &mut Repeats, a: &Player, b: &Player) {
        repeats.add(&Pairing::new(a.clone(), b.clone()));
    }

    fn games(out: &Pairings) -> Vec<(String, String)> {
        let mut g: Vec<(String, String)> = out
            .pairings
            .iter()
            .map(|p| {
                let mut pair = [p.first.name.clone(), p.second.name.clone()];
                pair.sort();
                (pair[0].clone(), pair[1].clone())
            })
            .collect();
        g.sort();
        g
    }

    fn expect(pairs: &[(&str, &str)]) -> Vec<(String, String)> {
        let mut g: Vec<(String, String)> = pairs
            .iter()
            .map(|(a, b)| (a.to_string(), b.to_string()))
            .collect();
        g.sort();
        g
    }

    #[test]
    fn split_swiss_pairs_each_group_top_half_against_bottom_half() {
        let field: Vec<Player> = (1..=8)
            .map(|i| player(&format!("A{i}"), 2.0))
            .chain((1..=8).map(|i| player(&format!("B{i}"), 1.0)))
            .collect();
        let out = pair_split_swiss_players(&field, &Repeats::default(), SplitRepeats::Minimal, 30)
            .unwrap();
        assert_eq!(
            games(&out),
            expect(&[
                ("A1", "A5"),
                ("A2", "A6"),
                ("A3", "A7"),
                ("A4", "A8"),
                ("B1", "B5"),
                ("B2", "B6"),
                ("B3", "B7"),
                ("B4", "B8"),
            ])
        );
    }

    #[test]
    fn split_swiss_avoids_a_repeat_within_the_group() {
        let field: Vec<Player> = (1..=8).map(|i| player(&format!("A{i}"), 2.0)).collect();
        let mut repeats = Repeats::default();
        met(&mut repeats, &field[0], &field[4]);
        let out = pair_split_swiss_players(&field, &repeats, SplitRepeats::Minimal, 30).unwrap();
        let g = games(&out);
        assert!(!g.contains(&("A1".to_string(), "A5".to_string())), "{g:?}");
        // The cheapest way round it moves two games one place: 1-6, 2-5.
        assert_eq!(
            g,
            expect(&[("A1", "A6"), ("A2", "A5"), ("A3", "A7"), ("A4", "A8")])
        );
    }

    #[test]
    fn split_swiss_floats_the_bottom_of_an_odd_group_into_the_next_split() {
        // Five on two wins, five on one. A5 floats down and, as in the Dutch
        // system, the lower group is split again with it on top: A5 B1 B2
        // against B3 B4 B5.
        let field: Vec<Player> = (1..=5)
            .map(|i| player(&format!("A{i}"), 2.0))
            .chain((1..=5).map(|i| player(&format!("B{i}"), 1.0)))
            .collect();
        let out = pair_split_swiss_players(&field, &Repeats::default(), SplitRepeats::Minimal, 30)
            .unwrap();
        assert_eq!(
            games(&out),
            expect(&[
                ("A1", "A3"),
                ("A2", "A4"),
                ("A5", "B3"),
                ("B1", "B4"),
                ("B2", "B5")
            ])
        );
    }

    /// Four on two wins who have all met each other, four on one who have not.
    fn exhausted_top_group() -> (Vec<Player>, Repeats) {
        let field: Vec<Player> = (1..=4)
            .map(|i| player(&format!("A{i}"), 2.0))
            .chain((1..=4).map(|i| player(&format!("B{i}"), 1.0)))
            .collect();
        let mut repeats = Repeats::default();
        for i in 0..4 {
            for j in (i + 1)..4 {
                met(&mut repeats, &field[i], &field[j]);
            }
        }
        (field, repeats)
    }

    fn repeats_in(out: &Pairings, repeats: &Repeats) -> usize {
        out.pairings.iter().filter(|p| repeats.get(p) > 0).count()
    }

    #[test]
    fn split_swiss_steps_round_a_repeat_when_that_is_cheaper() {
        // A1 v A5 is the split's first game but a rematch; moving two games one
        // place (1-6, 2-5) costs 2, under the weight of 30.
        let field: Vec<Player> = (1..=8).map(|i| player(&format!("A{i}"), 2.0)).collect();
        let mut repeats = Repeats::default();
        met(&mut repeats, &field[0], &field[4]);
        let out = pair_split_swiss_players(&field, &repeats, SplitRepeats::Allowed, 30).unwrap();
        assert_eq!(
            games(&out),
            expect(&[("A1", "A6"), ("A2", "A5"), ("A3", "A7"), ("A4", "A8")])
        );
        // With no weight on repeats, the split wins and the rematch stands.
        let out = pair_split_swiss_players(&field, &repeats, SplitRepeats::Allowed, 0).unwrap();
        assert_eq!(repeats_in(&out, &repeats), 1, "{:?}", games(&out));
    }

    #[test]
    fn split_swiss_keeps_a_score_group_together_at_the_cost_of_repeats() {
        let (field, repeats) = exhausted_top_group();
        let out = pair_split_swiss_players(&field, &repeats, SplitRepeats::Allowed, 30).unwrap();
        assert_eq!(repeats_in(&out, &repeats), 2, "{:?}", games(&out));
    }

    #[test]
    fn split_swiss_min_and_no_repeats_cross_groups_instead() {
        let (field, repeats) = exhausted_top_group();
        for mode in [SplitRepeats::Minimal, SplitRepeats::Forbidden] {
            let out = pair_split_swiss_players(&field, &repeats, mode, 30).unwrap();
            assert_eq!(repeats_in(&out, &repeats), 0, "{mode:?}: {:?}", games(&out));
        }
    }

    #[test]
    fn split_swiss_no_repeats_gives_up_rather_than_repeat() {
        let field = vec![player("A1", 1.0), player("A2", 1.0)];
        let mut repeats = Repeats::default();
        met(&mut repeats, &field[0], &field[1]);
        assert!(pair_split_swiss_players(&field, &repeats, SplitRepeats::Forbidden, 30).is_none());
        let out = pair_split_swiss_players(&field, &repeats, SplitRepeats::Minimal, 30).unwrap();
        assert_eq!(repeats_in(&out, &repeats), 1);
    }

    /// The repeat limit is raised to get a *particular* score group paired; it
    /// must not stay raised for the groups below it.
    ///
    /// Group A (4 players on 5 points) cannot be paired at all without a rematch
    /// — A2, A3 and A4 have all met each other, so every one of them can only
    /// play A1 — which forces `nrep` up. Group B is two players on 4 points who
    /// have also met, but who have *not* met anyone in group C. With the limit
    /// still relaxed, B1 v B2 looks acceptable and is paired as a rematch; reset,
    /// group B has no legal pairing at the strict limit, so players are promoted
    /// up from C and the rematch is avoided.
    #[test]
    fn a_raised_repeat_limit_does_not_leak_into_later_score_groups() {
        let a: Vec<Player> = (1..=4).map(|i| player(&format!("A{i}"), 5.0)).collect();
        let b: Vec<Player> = (1..=2).map(|i| player(&format!("B{i}"), 4.0)).collect();
        // Six, so the bottom group is not merged upward into B.
        let c: Vec<Player> = (1..=6).map(|i| player(&format!("C{i}"), 3.0)).collect();

        let mut repeats = Repeats::default();
        met(&mut repeats, &a[1], &a[2]);
        met(&mut repeats, &a[1], &a[3]);
        met(&mut repeats, &a[2], &a[3]);
        met(&mut repeats, &b[0], &b[1]);

        let field: Vec<Player> = a.iter().chain(&b).chain(&c).cloned().collect();
        let out = pair_swiss_players(&field, &repeats, &SwissConfig::default());

        let paired_together = out.pairings.iter().any(|p| {
            matches!(
                (p.first.name.as_str(), p.second.name.as_str()),
                ("B1", "B2") | ("B2", "B1")
            )
        });
        assert!(
            !paired_together,
            "B1 and B2 have already met and had unmet opponents available; \
             they were rematched anyway: {:?}",
            out.pairings
                .iter()
                .map(|p| (p.first.name.as_str(), p.second.name.as_str()))
                .collect::<Vec<_>>()
        );
    }
}
