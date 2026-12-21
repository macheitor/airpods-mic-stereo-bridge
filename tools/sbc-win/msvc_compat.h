/* Force-included when building libsbc with MSVC (see build-sbc.cmd).
 * libsbc is written for GCC; these definitions turn its GCC extensions into no-ops or MSVC
 * equivalents. SIMD paths stay off (they need __GNUC__ and __x86_64__), the portable C code is used. */
#pragma once
#include <stdint.h>
#include <BaseTsd.h>
typedef SSIZE_T ssize_t;
#define __attribute__(x)
#define inline __inline
#define __LITTLE_ENDIAN 1234
#define __BIG_ENDIAN 4321
#define __BYTE_ORDER __LITTLE_ENDIAN
