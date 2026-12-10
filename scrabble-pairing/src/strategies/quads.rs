//! Quad and sixes strategies. Players are split into small groups (4 or 6) that
//! play an internal round robin over a few rounds.
//!
//! These strategies assume an even field that is `4n` or `4n+2` (quads) / a
//! valid sixes size. A malformed field yields no pairings rather than panicking.

use std::cmp::Reverse;
use std::collections::{HashMap, HashSet};

use crate::round_pairing::RoundPairing;
use crate::standings::{Pairings, Player, BYE_NAME};

use super::{guard_no_dropped_in_block, Ctx};

// Rounds in a quads block's rotation (a quad's full round robin) and in a
// sixes block's (a hex's).
const QUADS_CYCLE: usize = 3;
const SIXES_CYCLE: usize = 5;

/// The rounds of `rp`'s block: every entry with its strategy and start round.
fn block_rounds(ctx: &Ctx, rp: &RoundPairing) -> HashSet<i32> {
    ctx.round_pairings
        .iter()
        .filter(|o| o.pairing == rp.pairing && o.start_round == rp.start_round)
        .map(|o| o.round)
        .collect()
}

/// Start-round standings for a quad/sixes round, with a phantom bye appended
/// for an odd field so it divides into whole quads/hexes. Whoever is grouped
/// with the bye sits the round out; `place_bye` decides who that is.
fn quad_standings(ctx: &Ctx, rp: &RoundPairing) -> Result<Vec<Player>, String> {
    guard_no_dropped_in_block(ctx, &block_rounds(ctx, rp), "quad block", "quad blocks")?;
    Ok(ctx.standings_with_phantom_bye(rp.start_round))
}

/// Byes before a block: how many each player has had, and who had the bye in
/// the round just before it. Only rounds before the block count, so every
/// round of the block sees the same history and the block pairs the same way
/// whenever it is (re)paired.
struct ByeHistory {
    counts: HashMap<String, i32>,
    previous_round: HashSet<String>,
}

fn bye_history(ctx: &Ctx, first_round: i32) -> ByeHistory {
    let mut history = ByeHistory {
        counts: HashMap::new(),
        previous_round: HashSet::new(),
    };
    let games = ctx
        .slips
        .iter()
        .map(|s| (s.round, &s.winner_name, &s.loser_name))
        .chain(
            ctx.drafted
                .iter()
                .flat_map(|(&r, games)| games.iter().map(move |(a, b)| (r, a, b))),
        );
    for (round, a, b) in games {
        if round >= first_round {
            continue;
        }
        let player = if a.eq_ignore_ascii_case(BYE_NAME) {
            b
        } else if b.eq_ignore_ascii_case(BYE_NAME) {
            a
        } else {
            continue;
        };
        *history.counts.entry(player.clone()).or_insert(0) += 1;
        if round == first_round - 1 {
            history.previous_round.insert(player.clone());
        }
    }
    history
}

/// The bye policy for quad and sixes blocks — the one place it is decided.
///
/// Principles, in order of strength: nobody has byes in back-to-back rounds
/// (strict); nobody gets more byes than they need to; and, all else equal,
/// the lowest-ranked player sits out. As a first heuristic:
///
/// 1. The bye goes in the leftover group (`groups`' last), or, when the field
///    divides exactly, in the last group formed. If grouping put it elsewhere
///    it swaps places with that group's lowest-ranked player.
/// 2. Within that group, whoever has had the fewest byes before the block
///    (then the lowest-ranked) gets the block's earliest bye, and so on down.
/// 3. Except that whoever had the bye in the round just before the block never
///    takes the block's first bye. Within the block each player meets the bye
///    at most once per round robin, so that is the only back-to-back risk.
fn place_bye(
    groups: &mut [Vec<Player>],
    standings: &[Player],
    history: &ByeHistory,
    block_len: usize,
    cycle: usize,
) {
    let Some(target) = groups.len().checked_sub(1) else {
        return;
    };
    let Some((gi, si)) = groups
        .iter()
        .enumerate()
        .find_map(|(gi, g)| g.iter().position(Player::is_bye).map(|si| (gi, si)))
    else {
        return;
    };
    let rank: HashMap<&str, usize> = standings
        .iter()
        .enumerate()
        .map(|(i, p)| (p.name.as_str(), i))
        .collect();
    let rank_of = |p: &Player| rank.get(p.name.as_str()).copied().unwrap_or(usize::MAX);

    if gi != target {
        let lowest = (0..groups[target].len())
            .max_by_key(|&j| rank_of(&groups[target][j]))
            .expect("a group is never empty");
        let moved = std::mem::replace(&mut groups[target][lowest], Player::bye());
        groups[gi][si] = moved;
    }

    // The bye sits in the group's last slot; find the block position at which
    // each other slot first meets it.
    let group = &mut groups[target];
    let bye_slot = group.len() - 1;
    let mut players: Vec<Player> = group.iter().filter(|p| !p.is_bye()).cloned().collect();
    let first_bye = |slot: usize| {
        (0..block_len).find(|&pos| {
            group_round(group.len(), pos % cycle)
                .iter()
                .any(|&[a, b]| (a, b) == (slot, bye_slot) || (b, a) == (slot, bye_slot))
        })
    };
    let mut slots: Vec<usize> = (0..bye_slot).collect();
    slots.sort_by_key(|&k| (first_bye(k).is_none(), first_bye(k)));

    let count = |p: &Player| history.counts.get(&p.name).copied().unwrap_or(0);
    players.sort_by_key(|p| (count(p), Reverse(rank_of(p))));

    let mut arranged: Vec<Option<Player>> = vec![None; group.len()];
    arranged[bye_slot] = Some(Player::bye());
    for slot in slots {
        let pick = if first_bye(slot) == Some(0) {
            players
                .iter()
                .position(|p| !history.previous_round.contains(&p.name))
                .unwrap_or(0)
        } else {
            0
        };
        arranged[slot] = Some(players.remove(pick));
    }
    *group = arranged
        .into_iter()
        .map(|p| p.expect("every slot filled"))
        .collect();
}

/// Place the bye (`place_bye`) and pair `groups` for `rp`'s round.
fn pair_block_round(
    ctx: &Ctx,
    rp: &RoundPairing,
    standings: &[Player],
    mut groups: Vec<Vec<Player>>,
    cycle: usize,
) -> Pairings {
    let rounds = block_rounds(ctx, rp);
    let first_round = rounds.iter().copied().min().unwrap_or(rp.round);
    let history = bye_history(ctx, first_round);
    place_bye(&mut groups, standings, &history, rounds.len(), cycle);
    pair_groups_at_position(&groups, quad_position(rp, ctx.round_pairings), cycle)
}

/// 0-based position of `rp` within its run of same-strategy, same-start_round
/// entries — i.e. which game of the quad rotation this round is.
fn quad_position(rp: &RoundPairing, round_pairings: &[RoundPairing]) -> usize {
    let mut pos = 0;
    for r in round_pairings {
        if r.pairing == rp.pairing && r.start_round == rp.start_round {
            if r.round == rp.round {
                return pos;
            }
            pos += 1;
        }
    }
    0
}

/// The pairs (by slot) a group of `len` plays at round position `pos`.
///
/// A circle-method round robin with the top seed (slot 0) fixed: it meets the
/// others bottom up, slot `len-1-pos` at round `pos`, so the top seed's
/// hardest game comes last. The rest sit on a circle around that opponent and
/// pair off across it. For four this is 1-4 2-3, 1-3 2-4, 1-2 3-4; for six
/// the first round is the fold (1-6 2-5 3-4). Rounds `0..len-1` are all
/// distinct.
fn group_round(len: usize, pos: usize) -> Vec<[usize; 2]> {
    let m = len - 1;
    let opp = m - 1 - pos % m; // the opponent's place on the circle of slots 1..len
    let mut out = vec![[0, opp + 1]];
    for i in 1..len / 2 {
        let (a, b) = ((opp + m - i) % m + 1, (opp + i) % m + 1);
        out.push([a.min(b), a.max(b)]);
    }
    out
}

/// Add the pairings for one round position across every group.
///
/// The block runs on its primary strategy's rotation, `cycle` rounds long (3
/// for quads, 5 for sixes), and starts it again after that. A group of
/// another size follows that rotation, not its own: a quads block's hex plays
/// only the first three rounds of its round robin, and a sixes field's
/// leftover eight or ten play the first five rounds of theirs.
fn pair_groups_at_position(groups: &[Vec<Player>], pos: usize, cycle: usize) -> Pairings {
    let pos = pos % cycle;
    let mut out = Pairings::new();
    for group in groups {
        for [a, b] in group_round(group.len(), pos) {
            if let (Some(pa), Some(pb)) = (group.get(a), group.get(b)) {
                out.add(pa.clone(), pb.clone());
            }
        }
    }
    out
}

/// Index up to which the field divides into whole quads (`None` if the field
/// size is not a valid quad configuration).
fn last_quad_position(n: usize) -> Option<usize> {
    match n % 4 {
        0 => Some(n),
        2 => n.checked_sub(6),
        _ => None,
    }
}

/// Index up to which the field divides into whole hexes (`None` if invalid).
/// What is left over (8 or 10 players, or a field of exactly 4) is one group.
fn last_hex_position(n: usize) -> Option<usize> {
    match n % 6 {
        0 => Some(n),
        2 => n.checked_sub(8),
        4 if n == 4 => Some(0),
        4 => n.checked_sub(10),
        _ => None,
    }
}

/// Append a trailing hex group (the bottom six players) if present.
fn maybe_add_hex(quads: &mut Vec<Vec<Player>>, standings: &[Player], last_quad: usize) {
    if last_quad < standings.len() {
        quads.push(standings[last_quad..].to_vec());
    }
}

pub fn pair_clustered_quads(ctx: &mut Ctx, rp: &RoundPairing) -> Result<Pairings, String> {
    let standings = quad_standings(ctx, rp)?;
    let last_quad = last_quad_position(standings.len())
        .ok_or_else(|| "field too small for quads".to_string())?;
    let mut quads: Vec<Vec<Player>> = Vec::new();
    let mut i = 0;
    while i < last_quad {
        quads.push(standings[i..i + 4].to_vec());
        i += 4;
    }
    maybe_add_hex(&mut quads, &standings, last_quad);
    Ok(pair_block_round(ctx, rp, &standings, quads, QUADS_CYCLE))
}

pub fn pair_distributed_quads(ctx: &mut Ctx, rp: &RoundPairing) -> Result<Pairings, String> {
    let standings = quad_standings(ctx, rp)?;
    let last_quad = last_quad_position(standings.len())
        .ok_or_else(|| "field too small for quads".to_string())?;
    let (rest, hex) = split_leftover(&standings, standings.len() - last_quad, false);
    let mut quads = deal(&rest, rest.len() / 4);
    push_nonempty(&mut quads, hex);
    Ok(pair_block_round(ctx, rp, &standings, quads, QUADS_CYCLE))
}

pub fn pair_equalized_quads(ctx: &mut Ctx, rp: &RoundPairing) -> Result<Pairings, String> {
    let standings = quad_standings(ctx, rp)?;
    let last_quad = last_quad_position(standings.len())
        .ok_or_else(|| "field too small for quads".to_string())?;
    let (rest, hex) = split_leftover(&standings, standings.len() - last_quad, true);
    let stride = rest.len() / 4;
    let mut quads = deal(&snake(&rest, rest.len(), stride), stride);
    push_nonempty(&mut quads, hex);
    Ok(pair_block_round(ctx, rp, &standings, quads, QUADS_CYCLE))
}

pub fn pair_sixes(ctx: &mut Ctx, rp: &RoundPairing) -> Result<Pairings, String> {
    let standings = quad_standings(ctx, rp)?;
    let last_hex = last_hex_position(standings.len())
        .ok_or_else(|| "field too small for sixes".to_string())?;
    // The leftover 8 or 10 (or a field of 4) play as one group.
    let (rest, leftover) = split_leftover(&standings, standings.len() - last_hex, true);
    let stride = rest.len() / 6;
    let mut hexes = deal(&snake(&rest, rest.len(), stride), stride);
    push_nonempty(&mut hexes, leftover);
    Ok(pair_block_round(ctx, rp, &standings, hexes, SIXES_CYCLE))
}

/// Deal `players` round-robin into `stride` groups (none if `stride` is 0).
fn deal(players: &[Player], stride: usize) -> Vec<Vec<Player>> {
    let mut groups: Vec<Vec<Player>> = vec![Vec::new(); stride];
    for (i, p) in players.iter().enumerate() {
        groups[i % stride].push(p.clone());
    }
    groups
}

fn push_nonempty(groups: &mut Vec<Vec<Player>>, group: Vec<Player>) {
    if !group.is_empty() {
        groups.push(group);
    }
}

/// Pull a leftover group of `size` out of the field the way the variant forms
/// its groups, rather than taking the bottom seeds. The group is conceptually
/// the variant's *last* group, only pulled out first to make the rest simple:
/// the field is cut into `size` bands of (as near as possible) equal length,
/// longer bands first, and the group takes one player from each — the bottom
/// of every band (`snaked` false, as distributed deals), or bottom and top
/// alternately (`snaked` true, as equalized snakes). When the field divides
/// exactly this is the variant's own last group, and seed 1 is never in it.
/// Returns (the rest of the field, the leftover group), both in seed order.
fn split_leftover(standings: &[Player], size: usize, snaked: bool) -> (Vec<Player>, Vec<Player>) {
    let n = standings.len();
    if size == 0 || size >= n {
        return if size == 0 {
            (standings.to_vec(), Vec::new())
        } else {
            (Vec::new(), standings.to_vec())
        };
    }
    let mut picked = vec![false; n];
    for band in 0..size {
        let (lo, hi) = ((band * n).div_ceil(size), ((band + 1) * n).div_ceil(size));
        picked[if snaked && band % 2 == 1 { lo } else { hi - 1 }] = true;
    }
    let (mut rest, mut group) = (Vec::new(), Vec::new());
    for (p, &is_picked) in standings.iter().zip(&picked) {
        if is_picked { &mut group } else { &mut rest }.push(p.clone());
    }
    (rest, group)
}

/// Snake-reorder the first `count` players in chunks of `stride`, flipping every
/// other chunk, so opponent-seed sums end up roughly equal.
fn snake(standings: &[Player], count: usize, stride: usize) -> Vec<Player> {
    let mut out: Vec<Player> = Vec::with_capacity(count);
    let mut flip = false;
    let mut i = 0;
    while i < count {
        let end = (i + stride).min(standings.len());
        let mut chunk: Vec<Player> = standings[i..end].to_vec();
        if flip {
            chunk.reverse();
        }
        flip = !flip;
        out.extend(chunk);
        i += stride;
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn players(names: &str) -> Vec<Player> {
        names
            .split(' ')
            .map(|n| {
                if n == "bye" {
                    Player::bye()
                } else {
                    Player::new(n)
                }
            })
            .collect()
    }

    fn history(counts: &[(&str, i32)], previous_round: &[&str]) -> ByeHistory {
        ByeHistory {
            counts: counts.iter().map(|&(n, c)| (n.to_string(), c)).collect(),
            previous_round: previous_round.iter().map(|n| n.to_string()).collect(),
        }
    }

    /// Who sits out at each block position, for a group holding the bye.
    fn byes_by_round(group: &[Player], block_len: usize, cycle: usize) -> Vec<String> {
        let bye = group.iter().position(Player::is_bye).unwrap();
        (0..block_len)
            .map(|pos| {
                let [a, b] = *group_round(group.len(), pos % cycle)
                    .iter()
                    .find(|&&[a, b]| a == bye || b == bye)
                    .unwrap();
                group[if a == bye { b } else { a }].name.clone()
            })
            .collect()
    }

    #[test]
    fn quads_keep_their_rotation() {
        let rounds: Vec<_> = (0..3).map(|pos| group_round(4, pos)).collect();
        assert_eq!(
            rounds,
            [[[0, 3], [1, 2]], [[0, 2], [1, 3]], [[0, 1], [2, 3]]]
        );
    }

    #[test]
    fn the_top_seed_meets_the_rest_bottom_up() {
        for len in [4, 6, 8, 10] {
            let opponents: Vec<usize> = (0..len - 1)
                .map(|pos| group_round(len, pos)[0][1])
                .collect();
            assert_eq!(
                opponents,
                (1..len).rev().collect::<Vec<_>>(),
                "group of {len}"
            );
        }
        assert_eq!(group_round(6, 0), [[0, 5], [1, 4], [2, 3]]);
    }

    #[test]
    fn every_group_round_robin_is_complete() {
        for len in [4, 6, 8, 10] {
            let mut met = HashSet::new();
            for pos in 0..len - 1 {
                let round = group_round(len, pos);
                let seats: HashSet<usize> = round.iter().flatten().copied().collect();
                assert_eq!(seats.len(), len, "group of {len}, round {pos}");
                for [a, b] in round {
                    assert!(met.insert((a, b)), "group of {len}: {a}-{b} repeats");
                }
            }
            assert_eq!(met.len(), len * (len - 1) / 2);
        }
    }

    #[test]
    fn the_bye_moves_to_the_last_group() {
        // Equalized 7: the snake leaves the bye with seed 1. It goes to the
        // last group instead, swapping with that group's lowest-ranked player.
        let standings = players("A B C D E F G bye");
        let mut groups = vec![players("A D E bye"), players("B C F G")];
        place_bye(&mut groups, &standings, &history(&[], &[]), 3, 3);
        let mut first: Vec<String> = groups[0].iter().map(|p| p.name.clone()).collect();
        first.sort();
        assert_eq!(first, ["A", "D", "E", "G"]);
        // Nobody has had a bye: lowest-ranked first.
        assert_eq!(byes_by_round(&groups[1], 3, 3), ["F", "C", "B"]);
    }

    #[test]
    fn fewest_byes_first_then_lowest_rank() {
        let standings = players("A B C D E F G bye");
        let mut groups = vec![players("A B C D"), players("E F G bye")];
        place_bye(&mut groups, &standings, &history(&[("G", 1)], &[]), 3, 3);
        assert_eq!(byes_by_round(&groups[1], 3, 3), ["F", "E", "G"]);
    }

    #[test]
    fn no_bye_straight_after_one() {
        // G is first in line but had the bye in the round before the block,
        // so G waits a round.
        let standings = players("A B C D E F G bye");
        let mut groups = vec![players("A B C D"), players("E F G bye")];
        place_bye(&mut groups, &standings, &history(&[], &["G"]), 3, 3);
        assert_eq!(byes_by_round(&groups[1], 3, 3), ["F", "G", "E"]);
    }

    #[test]
    fn a_leftover_group_of_ten_gives_five_byes_in_priority_order() {
        let standings = players("A B C D E F G H I J K L M N O bye");
        let mut groups = vec![players("A D G J M O"), players("B C E F H I K L N bye")];
        let h = history(&[("N", 1), ("L", 1)], &[]);
        place_bye(&mut groups, &standings, &h, 5, 5);
        assert_eq!(byes_by_round(&groups[1], 5, 5), ["K", "I", "H", "F", "E"]);
    }
}
