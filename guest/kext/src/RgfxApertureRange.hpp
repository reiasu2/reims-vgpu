// The part of a display's scanout room given to IOFramebuffer.
#ifndef RGFX_APERTURE_RANGE_HPP_
#define RGFX_APERTURE_RANGE_HPP_

#include "RgfxDisplayTable.hpp"

struct RgfxApertureRange {
	RgfxRoom room;
	uint64_t length;

	bool inBar5() const { return room.offset >= RGFX_SCANOUTS_OFFSET; }
	uint64_t barOffset() const
	{
		return inBar5() ? room.offset - RGFX_SCANOUTS_OFFSET : room.offset;
	}

	bool fitsBar(uint64_t barLength) const
	{
		const uint64_t end = inBar5() ? UINT64_MAX : RGFX_SCANOUTS_OFFSET;
		const uint64_t from = barOffset();
		return length && length <= room.length && room.length <= end - room.offset &&
		       from <= barLength && length <= barLength - from;
	}

	bool fitsSegment(uint64_t physical, uint64_t available) const
	{
		return length && physical && length <= available && length <= UINT64_MAX - physical;
	}
};

#endif // RGFX_APERTURE_RANGE_HPP_
