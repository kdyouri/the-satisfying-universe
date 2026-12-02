"""Owner-defined content categories with concrete seed libraries and trope bans.

A category is no longer a vague theme: each slot's brief receives the category
description, two dated concrete seed ideas and the shared visual identity, so the
creative model cannot fall back to the most statistically common tropes.
"""

import random
import re

CATEGORIES = (
    (
        "oddly_satisfying",
        "Perfect cuts, seamless fits, clever mechanisms and satisfying transformations; "
        "precise, deliberate motion.",
    ),
    (
        "surreal_impossible",
        "Impossible scenes, miniature worlds and dreamlike visual illusions that stay coherent.",
    ),
    (
        "hypnotic_visuals",
        "Liquids, colors, symmetries and repetitive mesmerizing motion.",
    ),
    (
        "ai_comedy_animals",
        "Animals in human-like situations, gentle visual humor and surprising twists; "
        "family-friendly and kind.",
    ),
    (
        "relaxing_magical_worlds",
        "Miniature gardens, fantastical landscapes, nature and escape; a calm magical atmosphere.",
    ),
    (
        "satisfying_cleaning",
        "Deep-cleaning transformations on neglected objects and surfaces; patient progress "
        "from dirty to spotless with visible texture changes.",
    ),
    (
        "garden_cuts",
        "Crisp garden and wood cutting: pruning, mowing, hedge shaping and sawdust reveals "
        "with clean, decisive edges.",
    ),
)

SEEDS: dict[str, tuple[str, ...]] = {
    "oddly_satisfying": (
        "a razor-thin blade parting a block of deep-purple wax to reveal a flawless mirror face",
        "hand-cut wooden dovetail joints sliding together with a soft click, closing with no "
        "visible seam",
        "a mechanical watch mechanism assembling itself gear by gear until the balance wheel "
        "starts ticking",
        "an ice sphere dropping perfectly into a cut-copper cradle without a single crack",
        "a guillotine trimmer squaring a stack of colored paper into one crisp edge",
        "magnetic spheres snapping one by one into a tight hexagonal lattice",
        "a marble running through a hand-built wooden track and settling exactly into its "
        "final notch",
        "a paint roller laying one seamless stripe that meets the previous stripe edge to edge",
        "zipper teeth closing in perfect rhythm along a leather seam",
        "a cascade of dominoes in rising sizes ending with the last piece ringing a tiny brass "
        "bell",
        "the final puzzle piece drifting down and clicking into the last empty gap",
        "a drawer sliding shut on silent felt runners, aligning flush with the frame",
    ),
    "surreal_impossible": (
        "a full-sailed sailboat drifting through a wheat field that ripples exactly like water",
        "a teacup-sized hot-air balloon lifting a paper village into the sunset clouds",
        "a door in a sand dune opening onto a quiet underwater garden, dry sand and still water "
        "meeting without mixing",
        "a spiral staircase of open books winding up out of a giant dictionary, loose pages "
        "fluttering away like leaves",
        "an iceberg floating in a warm cup of tea while steam curls around miniature glaciers",
        "a match flaring to light a campfire that burns calmly beneath the water of a fishbowl",
        "stepping-stone slices of glowing citrus crossing a dark pond at dusk",
        "a floating cloud squeezing a waterfall upward and back over the mountain top",
        "a toy train circling a mossy tabletop mountain, its smoke becoming real miniature "
        "clouds",
        "a snail drawing a trail of tiny glowing stars across wet dark stone",
    ),
    "hypnotic_visuals": (
        "ferrofluid rising into a perfect crown of spikes as a magnet glides under dark glass",
        "dark chocolate and honey spiraling into a smooth double ribbon that folds onto itself",
        "ink drops blooming in reverse as a colored cloud retracts neatly into a glass dropper",
        "soap bubbles freezing one by one while frost crystals race across each film",
        "tumbled glass shards settling into flawless six-fold kaleidoscope symmetry",
        "lamp oil blobs in a tall glass merging and dividing in a calm metronome rhythm",
        "a metronome line of droplets merging and popping on a fresh lotus leaf",
        "water peeling off a spinning wet leaf in perfect helical ribbons",
        "an air bubble climbing through stacked layers of honey, oil and water without mixing",
        "a chain of linked hourglasses flipping in sequence, each triggering the next grain "
        "flow",
    ),
    "ai_comedy_animals": (
        "a hedgehog barista balancing a tiny espresso cup on its spines and sliding it along a "
        "wooden counter",
        "a capybara in a bamboo zen garden guiding a line of ducklings through a tiny waterwheel",
        "an octopus conducting a shell orchestra from inside a glowing glass tank",
        "a raccoon politely returning a dropped acorn to a squirrel and taking a small bow",
        "a pufferfish inflating gently to lift a frog passenger like a balloon over a pond",
        "a ginger cat watering a row of seedlings with a comically small watering can",
        "a penguin sliding down a marble counter and landing with a polite bow",
        "an owl librarian fanning dust off a tiny book with one wing",
        "a tortoise polishing its shell to a mirror shine and studying the reflection",
        "a bear cub sharing a tiny umbrella with a duck on a rainy boardwalk",
    ),
    "relaxing_magical_worlds": (
        "fog rolling through a moss terrarium with miniature mountains and a glowing paper "
        "lantern",
        "a bonsai forest with a waterfall feeding a tiny koi pond at its roots",
        "an abandoned greenhouse reclaimed by bioluminescent flowers opening one by one at dusk",
        "a floating heather island with a stone bridge arching over its waterfall edge",
        "a miniature canal town where autumn leaves drift like gondolas between moss buildings",
        "a tea field on a cloud hillside with morning mist combing through the rows",
        "a lighthouse of stacked seashells guiding glowing plankton through the night surf",
        "rain passing over a village of mushroom houses while each tiny window lights up",
        "a sand garden where a slow rake draws wave patterns that become real ripples",
        "a snowy hot spring where steam curls into the shapes of resting cranes",
    ),
    "satisfying_cleaning": (
        "a pressure washer erasing years of moss from pale stone in one perfect pass",
        "a squeegee pulling one clean stripe through soap suds down a tall window",
        "steam dissolving baked-on grease from a copper pan until it mirrors the light",
        "a brass wire brush unwinding rust from a vintage wrench and revealing the metal grain",
        "a foam cannon coating a dusty bicycle, then a rinse revealing a factory-fresh gleam",
        "a carpet rake lifting a crushed rug into even springy lines",
        "a microfiber glide across a fogged mirror, each pass revealing sharp clarity",
        "a vacuum pulling dust lines out of deep velvet upholstery in slow overlapping passes",
        "a scraper peeling dried paint off glass in one unbroken curly ribbon",
        "suds draining in a slow spiral around a patio drain as the last stones emerge spotless",
    ),
    "garden_cuts": (
        "pruning shears parting a grapevine branch with one crisp click",
        "a lawnmower laying the first perfect stripe across morning dew",
        "a hedge trimmer squaring a boxwood cube while clippings fall like green snow",
        "a scythe sweeping through tall meadow grass in one smooth arc",
        "a splitting axe opening a knotted log to reveal amber heartwood",
        "a saw squaring a cedar beam with a curl of fragrant shavings",
        "secateurs harvesting ripe figs one by one, each stem parting softly",
        "a string trimmer edging a gravel path into razor-crisp definition",
        "a carving knife removing a pumpkin lid in one clean circular cut",
        "a band saw slicing a branch into discs, each face revealing perfect growth rings",
    ),
}

TROPE_BLACKLIST = (
    "a hamster or other small animal dressed as a chef cooking in a kitchen",
    "a hydraulic press flattening everyday objects",
    "a knife slicing kinetic sand, soap bars or glossy slime",
    "paint or milk poured onto a spinning surface",
    "honey drizzling over fresh fruit in slow motion",
    "colorful water beads bursting in slow motion",
    "a meat grinder extruding long colorful coils",
    "shaving foam smeared by hand over a glass surface",
)

IDENTITY = (
    "Keep the shared TechnoInno visual identity: one continuous scene, soft cinematic "
    "macro lighting, a calming palette, realistic physics, no people, no cuts, no text."
)

CATEGORY_PATTERN = re.compile(r"^Content category ([a-z_]+): ")


def dated_seeds(key: str, date_iso: str, slot: int, seeds=None) -> tuple[str, str]:
    """Two distinct concrete seeds, deterministic for a given (key, date, slot)."""
    library = tuple(seeds) if seeds is not None else SEEDS[key]
    if len(library) < 2:
        raise ValueError(f"Category {key} needs at least two seed ideas")
    rng = random.Random(f"seeds:{date_iso}:{slot}:{key}")
    first, second = rng.sample(library, 2)
    return first, second


def theme_for(
    key: str,
    date_iso: str | None = None,
    slot: int | None = None,
    seeds=None,
    description: str | None = None,
) -> str:
    """Parseable category prefix plus dated seeds, trope bans and shared identity."""
    description = description or dict(CATEGORIES).get(key, "")
    if not description:
        raise KeyError(f"Unknown category key: {key}")
    seed_text = ""
    if date_iso is not None and slot is not None:
        first, second = dated_seeds(key, date_iso, slot, seeds)
        seed_text = (
            f' Suggested concrete seed ideas: pick one or invent fresher: "{first}"; '
            f'or "{second}".'
        )
    forbidden = " ".join(TROPE_BLACKLIST)
    theme = (
        f"Content category {key}: {description}{seed_text}"
        f" Forbidden overused tropes: {forbidden}. {IDENTITY}"
    )
    return theme


def category_of(concept: str) -> str | None:
    match = CATEGORY_PATTERN.match(concept or "")
    return match.group(1) if match else None
