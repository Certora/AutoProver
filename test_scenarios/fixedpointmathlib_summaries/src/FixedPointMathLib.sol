// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

/// Every function that certora/specs/summaries/FixedPointMathLib.spec summarizes, under the
/// Solmate and the Solady names. The 256-bit functions use checked arithmetic, so they revert
/// when x * y (or x * WAD) overflows or the divisor is zero, as both libraries document. The
/// test checks only those. fullMulDiv, fullMulDivUp and sqrt are here so that every summary
/// entry matches a function in the code.
library FixedPointMathLib {
    uint256 internal constant WAD = 1e18;

    // Solmate names
    function mulDivDown(uint256 x, uint256 y, uint256 d) internal pure returns (uint256) {
        return x * y / d;
    }

    function mulDivUp(uint256 x, uint256 y, uint256 d) internal pure returns (uint256) {
        uint256 p = x * y;
        return p / d + (p % d == 0 ? 0 : 1);
    }

    function mulWadDown(uint256 x, uint256 y) internal pure returns (uint256) {
        return mulDivDown(x, y, WAD);
    }

    function mulWadUp(uint256 x, uint256 y) internal pure returns (uint256) {
        return mulDivUp(x, y, WAD);
    }

    function divWadDown(uint256 x, uint256 y) internal pure returns (uint256) {
        return mulDivDown(x, WAD, y);
    }

    function divWadUp(uint256 x, uint256 y) internal pure returns (uint256) {
        return mulDivUp(x, WAD, y);
    }

    // Solady names
    function mulDiv(uint256 x, uint256 y, uint256 d) internal pure returns (uint256) {
        return mulDivDown(x, y, d);
    }

    function mulWad(uint256 x, uint256 y) internal pure returns (uint256) {
        return mulDivDown(x, y, WAD);
    }

    function divWad(uint256 x, uint256 y) internal pure returns (uint256) {
        return mulDivDown(x, WAD, y);
    }

    function fullMulDiv(uint256 x, uint256 y, uint256 d) internal pure returns (uint256) {
        return mulDivDown(x, y, d);
    }

    function fullMulDivUp(uint256 x, uint256 y, uint256 d) internal pure returns (uint256) {
        return mulDivUp(x, y, d);
    }

    function sqrt(uint256 x) internal pure returns (uint256 z) {
        z = x;
        uint256 y = (x + 1) / 2;
        while (y < z) {
            z = y;
            y = (x / y + y) / 2;
        }
    }
}
