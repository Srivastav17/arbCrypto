// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

/// @notice TEST ONLY (local fork): stands in for BlockRazor's proxyBid contract and records the last bid.
contract TestProxyBid {
    address public lastRefund;
    uint256 public lastCfg;
    uint256 public total;

    function proxyBid(address refundAddress, uint256 refundCfg) external payable {
        require(msg.value > 0, "bid must be > 0");
        lastRefund = refundAddress;
        lastCfg = refundCfg;
        total += msg.value;
    }
}
