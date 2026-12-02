// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

import {FixedPointMathLib} from "./FixedPointMathLib.sol";

contract FixedPointMathHarness {
    function mulDivDown(uint256 x, uint256 y, uint256 d) external pure returns (uint256) { return FixedPointMathLib.mulDivDown(x, y, d); }
    function mulDivUp(uint256 x, uint256 y, uint256 d) external pure returns (uint256) { return FixedPointMathLib.mulDivUp(x, y, d); }
    function mulWadDown(uint256 x, uint256 y) external pure returns (uint256) { return FixedPointMathLib.mulWadDown(x, y); }
    function mulWadUp(uint256 x, uint256 y) external pure returns (uint256) { return FixedPointMathLib.mulWadUp(x, y); }
    function divWadDown(uint256 x, uint256 y) external pure returns (uint256) { return FixedPointMathLib.divWadDown(x, y); }
    function divWadUp(uint256 x, uint256 y) external pure returns (uint256) { return FixedPointMathLib.divWadUp(x, y); }
    function mulDiv(uint256 x, uint256 y, uint256 d) external pure returns (uint256) { return FixedPointMathLib.mulDiv(x, y, d); }
    function mulWad(uint256 x, uint256 y) external pure returns (uint256) { return FixedPointMathLib.mulWad(x, y); }
    function divWad(uint256 x, uint256 y) external pure returns (uint256) { return FixedPointMathLib.divWad(x, y); }
    function fullMulDiv(uint256 x, uint256 y, uint256 d) external pure returns (uint256) { return FixedPointMathLib.fullMulDiv(x, y, d); }
    function fullMulDivUp(uint256 x, uint256 y, uint256 d) external pure returns (uint256) { return FixedPointMathLib.fullMulDivUp(x, y, d); }
    function sqrt(uint256 x) external pure returns (uint256) { return FixedPointMathLib.sqrt(x); }
}
