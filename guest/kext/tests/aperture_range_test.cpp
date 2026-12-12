// The system aperture and the owner's whole VRAM room use the same BAR-relative range rules.
#include "RgfxApertureRange.hpp"

#include <cstdio>
#include <cstdlib>

namespace {
int checks = 0;

void check(bool ok, const char *what)
{
	checks++;
	if (!ok) {
		std::fprintf(stderr, "aperture_range_test: FAILED: %s\n", what);
		std::exit(1);
	}
}
} // namespace

int main()
{
	const uint64_t bar2 = RGFX_SCANOUTS_OFFSET, bar5 = RGFX_SCANOUTS_SPAN;
	const uint64_t cursor = 256 * 256 * 4;
	const RgfxRoom primary = rgfxDisplayRoom(bar2, cursor, 0, 4, true);
	const RgfxApertureRange aperture = {primary, 14336ull * 2016};
	check(!aperture.inBar5() && aperture.barOffset() == RGFX_ALLOCATIONS_OFFSET &&
	          aperture.fitsBar(bar2), "3584 x 2016 scanout in BAR 2");
	check(RgfxApertureRange{primary, primary.length}.fitsBar(bar2), "the owner's whole room");
	const RgfxRoom split = rgfxDisplayRoom(bar2, cursor, 2, 4);
	const RgfxApertureRange head = {split, split.length};
	check(!head.inBar5() && head.barOffset() == primary.offset + 2 * split.length &&
	          head.fitsBar(bar2), "a secondary display in BAR 2 starts at its own room");

	const RgfxApertureRange first = {rgfxDisplayRoom(bar2, cursor, 1, 4, true), 4096};
	check(first.inBar5() && first.barOffset() == 0 && first.fitsBar(bar5),
	      "the first BAR 5 room starts at BAR-relative zero");
	const RgfxApertureRange last = {rgfxDisplayRoom(bar2, cursor, 3, 4, true), RGFX_SCANOUTS_ROOM};
	check(last.inBar5() && last.barOffset() == 2ull * RGFX_SCANOUTS_ROOM && last.fitsBar(bar5),
	      "the last BAR 5 room");
	const uint64_t roomEnd = last.barOffset() + last.length;
	check(last.fitsBar(roomEnd), "the last room fits exactly");
	check(!last.fitsBar(roomEnd - 1), "the last byte lies outside a short BAR 5");
	check(!first.fitsBar(0), "BAR 5 has no bytes");
	check(!aperture.fitsBar(0), "BAR 2 has no bytes");
	check(!RgfxApertureRange{rgfxDisplayRoom(bar2, cursor, 4, 4, true), 1}.fitsBar(bar5),
	      "a display past the count has no room");
	check(!RgfxApertureRange{primary, 0}.fitsBar(bar2), "zero-length request");
	check(!RgfxApertureRange{primary, primary.length + 1}.fitsBar(bar2),
	      "the request would enter the next allocation");
	check(!RgfxApertureRange{{primary.offset, 4095}, 4096}.fitsBar(bar2),
	      "page rounding takes an otherwise fitting frame past its room");
	check(!head.fitsBar(split.offset) && !head.fitsBar(split.offset - 1),
	      "BAR ends at or before the room starts");
	check(!RgfxApertureRange{{bar2 - 1, 2}, 2}.fitsBar(bar2 + 1),
	      "BAR 2 cannot extend a range across the BAR 5 boundary");
	check(!RgfxApertureRange{{UINT64_MAX - 1, 2}, 1}.fitsBar(UINT64_MAX),
	      "the room's end wraps even though its requested prefix fits");
	check(RgfxApertureRange{{UINT64_MAX - 1, 1}, 1}.fitsBar(UINT64_MAX),
	      "the exclusive end fits exactly");

	const uint64_t phys = (1ull << 32) + primary.offset;
	check(!RgfxApertureRange{primary, 0}.fitsSegment(phys, 0), "zero-length physical range");
	check(aperture.fitsSegment(phys, aperture.length), "exact contiguous segment above 4 GiB");
	check(aperture.fitsSegment(phys, primary.length), "segment larger than the aperture");
	check(!aperture.fitsSegment(phys, aperture.length - 1), "one byte in the next segment");
	check(!aperture.fitsSegment(phys, 0), "empty segment");
	check(!aperture.fitsSegment(0, primary.length), "no physical address");
	check(aperture.fitsSegment(UINT64_MAX - aperture.length, primary.length),
	      "the exclusive physical end fits exactly");
	check(!aperture.fitsSegment(UINT64_MAX - aperture.length + 1, primary.length),
	      "the exclusive physical end wraps");

	std::printf("aperture_range_test: OK (%d checks)\n", checks);
	return 0;
}
