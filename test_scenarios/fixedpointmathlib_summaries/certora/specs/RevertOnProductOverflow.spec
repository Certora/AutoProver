// Each 256-bit FixedPointMathLib function, called through its summary, reverts exactly when
// the 256-bit product overflows or the divisor is zero, and otherwise returns the exact
// floor or ceiling. The test copies the curated summaries into certora/specs/summaries/.
import "summaries/FixedPointMathLib.spec";

methods {
    function mulDivDown(uint256, uint256, uint256) external returns (uint256) envfree;
    function mulDivUp(uint256, uint256, uint256) external returns (uint256) envfree;
    function mulWadDown(uint256, uint256) external returns (uint256) envfree;
    function mulWadUp(uint256, uint256) external returns (uint256) envfree;
    function divWadDown(uint256, uint256) external returns (uint256) envfree;
    function divWadUp(uint256, uint256) external returns (uint256) envfree;
    function mulDiv(uint256, uint256, uint256) external returns (uint256) envfree;
    function mulWad(uint256, uint256) external returns (uint256) envfree;
    function divWad(uint256, uint256) external returns (uint256) envfree;
}

definition WAD() returns mathint = 1000000000000000000;

rule mulDivDownExact(uint256 x, uint256 y, uint256 d) {
    uint256 z = mulDivDown@withrevert(x, y, d);
    assert lastReverted <=> (d == 0 || x * y > max_uint256);
    assert !lastReverted => z == x * y / d;
}

rule mulDivUpExact(uint256 x, uint256 y, uint256 d) {
    uint256 z = mulDivUp@withrevert(x, y, d);
    assert lastReverted <=> (d == 0 || x * y > max_uint256);
    assert !lastReverted => z == (x * y + d - 1) / d;
}

rule mulWadDownExact(uint256 x, uint256 y) {
    uint256 z = mulWadDown@withrevert(x, y);
    assert lastReverted <=> x * y > max_uint256;
    assert !lastReverted => z == x * y / WAD();
}

rule mulWadUpExact(uint256 x, uint256 y) {
    uint256 z = mulWadUp@withrevert(x, y);
    assert lastReverted <=> x * y > max_uint256;
    assert !lastReverted => z == (x * y + WAD() - 1) / WAD();
}

rule divWadDownExact(uint256 x, uint256 y) {
    uint256 z = divWadDown@withrevert(x, y);
    assert lastReverted <=> (y == 0 || x * WAD() > max_uint256);
    assert !lastReverted => z == x * WAD() / y;
}

rule divWadUpExact(uint256 x, uint256 y) {
    uint256 z = divWadUp@withrevert(x, y);
    assert lastReverted <=> (y == 0 || x * WAD() > max_uint256);
    assert !lastReverted => z == (x * WAD() + y - 1) / y;
}

rule mulDivExact(uint256 x, uint256 y, uint256 d) {
    uint256 z = mulDiv@withrevert(x, y, d);
    assert lastReverted <=> (d == 0 || x * y > max_uint256);
    assert !lastReverted => z == x * y / d;
}

rule mulWadExact(uint256 x, uint256 y) {
    uint256 z = mulWad@withrevert(x, y);
    assert lastReverted <=> x * y > max_uint256;
    assert !lastReverted => z == x * y / WAD();
}

rule divWadExact(uint256 x, uint256 y) {
    uint256 z = divWad@withrevert(x, y);
    assert lastReverted <=> (y == 0 || x * WAD() > max_uint256);
    assert !lastReverted => z == x * WAD() / y;
}
