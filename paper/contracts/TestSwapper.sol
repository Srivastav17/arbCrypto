// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

import "./ArbExecutor.sol";

/// @notice TEST ONLY (local fork): one swap through ArbExecutor's own swap code, used by the test suite to
///         move a pool's price and create a real arbitrage gap on the fork.
contract TestSwapper is ArbExecutor {
    function swapOnce(Leg calldata l, address tokenIn, uint256 amountIn)
        external onlyOwner returns (address tokenOut, uint256 received) {
        return _swap(l, tokenIn, amountIn);
    }
}
