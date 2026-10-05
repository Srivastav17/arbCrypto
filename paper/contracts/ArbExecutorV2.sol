// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

interface IERC20V2 {
    function balanceOf(address account) external view returns (uint256);
    function transfer(address to, uint256 amount) external returns (bool);
}

interface IV2PairV2 {
    function token0() external view returns (address);
    function token1() external view returns (address);
    function getReserves() external view returns (uint112, uint112, uint32);
    function swap(uint256 amount0Out, uint256 amount1Out, address to, bytes calldata data) external;
}

/// BlockRazor backrun auction: the bid is paid inside the backrun transaction (address/params from the stream).
interface IProxyBid {
    function proxyBid(address refundAddress, uint256 refundCfg) external payable;
}

interface IV3PoolV2 {
    function token0() external view returns (address);
    function token1() external view returns (address);
    function swap(address recipient, bool zeroForOne, int256 amountSpecified, uint160 sqrtPriceLimitX96,
                  bytes calldata data) external returns (int256 amount0, int256 amount1);
}

/// @title ArbExecutorV2 - two-leg atomic DEX arbitrage that needs NO capital.
/// @notice Leg A is a flash swap: pool A sends the mid token first, inside its callback the mid token is sold on
///         pool B, pool A is paid the tokenIn it is owed, and the rest stays here as profit. If the final tokenIn
///         balance is not >= starting balance + minProfit, everything reverts.
///
///         Roles:
///           owner    (cold wallet)  - allow-lists pools, sets/replaces the executor, unpauses, withdraws (only to
///                                     itself). Immutable.
///           executor (hot key)      - can ONLY call execute() and pause(). It cannot withdraw, cannot add pools
///                                     and cannot send funds anywhere.
///         A stolen executor key can therefore only make trades through owner-approved pools that end with at
///         least the starting balance. The only BNB it can move is builder bids: paid ONLY to owner-approved bid
///         contracts, ONLY after a profitable trade, and never more than maxBidWei per trade.
///
///         Leg kinds: 0 = Uniswap-v2-style pair (feeBps = the pair's fee); 1 = v3 pool (PancakeSwap v3, Uniswap v3).
///         A v2 pool as leg A must call pancakeCall() (PancakeSwap v2); any v2 pair works as leg B.
contract ArbExecutorV2 {
    uint8 internal constant V2 = 0;
    uint8 internal constant V3 = 1;
    uint8 internal constant STAGE_FLASH = 1;   // callback from pool A: sell on B, repay A
    uint8 internal constant STAGE_PAY = 2;     // callback from pool B (v3): pay it the mid token
    uint160 internal constant MIN_SQRT_RATIO = 4295128739;
    uint160 internal constant MAX_SQRT_RATIO = 1461446703485210103287273052203988822378723970342;

    struct Leg {
        uint8 kind;      // 0 = v2 pair, 1 = v3 pool
        address pool;
        uint16 feeBps;   // v2 only, e.g. 25 = 0.25%
    }

    struct Bid {
        address target;         // auction contract (e.g. BlockRazor proxyBid); address(0) = no bid
        address refundAddress;  // from the stream
        uint256 refundCfg;      // from the stream
        uint256 value;          // BNB (wei) paid from this contract's balance
    }

    struct Flash {
        address tokenIn;
        address mid;
        Leg b;
        uint256 amountIn;     // the most pool A may be repaid
        uint256 start;        // tokenIn balance before the trade
        uint256 midBefore;    // mid-token balance before the trade (profits from earlier trades are not sold)
        uint256 minProfit;
    }

    address public immutable owner;
    address public executor;
    bool public paused;
    mapping(address => bool) public allowedPool;
    mapping(address => bool) public allowedBidTarget;
    uint256 public maxBidWei;

    // set only while execute() runs; zero otherwise, so no callback is accepted outside a trade
    address private expected;   // the only address allowed to call back right now
    uint256 private payCap;     // the most a leg-B v3 pool may take (the mid token we are selling)
    uint256 private midSold;    // mid token received from pool A in the current trade (for the event)

    event Executed(address indexed tokenIn, uint256 amountIn, address midToken, uint256 midOut, uint256 profit);
    event ExecutorSet(address executor);
    event PoolsSet(address[] pools, bool allowed);
    event BidSettingsSet(address target, bool allowed, uint256 maxBidWei);
    event Paused(address by);
    event Unpaused();

    constructor(address owner_, address executor_) {
        require(owner_ != address(0) && executor_ != address(0) && owner_ != executor_, "ARB: bad roles");
        owner = owner_;
        executor = executor_;
        emit ExecutorSet(executor_);
    }

    modifier onlyOwner() {
        require(msg.sender == owner, "ARB: not owner");
        _;
    }

    // ------------------------------------------------------------------ owner (cold wallet)
    function setExecutor(address executor_) external onlyOwner {
        require(executor_ != address(0) && executor_ != owner, "ARB: bad executor");
        executor = executor_;
        emit ExecutorSet(executor_);
    }

    function setPools(address[] calldata pools, bool allowed) external onlyOwner {
        for (uint256 i = 0; i < pools.length; i++) allowedPool[pools[i]] = allowed;
        emit PoolsSet(pools, allowed);
    }

    function setBidSettings(address target, bool allowed, uint256 maxBidWei_) external onlyOwner {
        allowedBidTarget[target] = allowed;
        maxBidWei = maxBidWei_;
        emit BidSettingsSet(target, allowed, maxBidWei_);
    }

    function unpause() external onlyOwner {
        paused = false;
        emit Unpaused();
    }

    /// Withdrawals can only ever go to the owner.
    function withdraw(address token, uint256 amount) external onlyOwner {
        require(IERC20V2(token).transfer(owner, amount), "ARB: withdraw failed");
    }

    function withdrawNative(uint256 amount) external onlyOwner {
        (bool ok, ) = payable(owner).call{value: amount}("");
        require(ok, "ARB: withdraw failed");
    }

    receive() external payable {}

    // ------------------------------------------------------------------ owner or executor
    /// Emergency stop. Either key can pause; only the owner can unpause.
    function pause() external {
        require(msg.sender == owner || msg.sender == executor, "ARB: not allowed");
        paused = true;
        emit Paused(msg.sender);
    }

    // ------------------------------------------------------------------ executor (hot key)
    /// @param maxBlock the trade reverts if it lands in a later block (stale opportunity)
    /// @param bid      builder payment, made only after the profit check passed (minProfit must already cover it)
    function execute(address tokenIn, uint256 amountIn, Leg calldata a, Leg calldata b, uint256 minProfit,
                     uint256 maxBlock, Bid calldata bid) external returns (uint256 profit) {
        require(msg.sender == executor, "ARB: not executor");
        require(!paused, "ARB: paused");
        require(block.number <= maxBlock, "ARB: too late");
        require(allowedPool[a.pool] && allowedPool[b.pool], "ARB: pool not allowed");
        require(amountIn > 0 && expected == address(0), "ARB: bad call");

        (address mid, bool zf) = _orient(a.pool, tokenIn);
        Flash memory f = Flash(tokenIn, mid, b, amountIn, IERC20V2(tokenIn).balanceOf(address(this)),
                               IERC20V2(mid).balanceOf(address(this)), minProfit);
        bytes memory data = abi.encode(STAGE_FLASH, f);

        expected = a.pool;
        if (a.kind == V3) {
            IV3PoolV2(a.pool).swap(address(this), zf, int256(amountIn),
                                   zf ? MIN_SQRT_RATIO + 1 : MAX_SQRT_RATIO - 1, data);
        } else if (a.kind == V2) {
            uint256 out = _v2AmountOut(a.pool, zf, amountIn, a.feeBps);
            require(out > 0, "ARB: zero output");
            IV2PairV2(a.pool).swap(zf ? 0 : out, zf ? out : 0, address(this), data);
        } else {
            revert("ARB: unknown pool kind");
        }
        expected = address(0);
        payCap = 0;

        uint256 end = IERC20V2(tokenIn).balanceOf(address(this));
        require(end >= f.start + minProfit, "ARB: profit below minimum");
        profit = end - f.start;
        emit Executed(tokenIn, amountIn, mid, midSold, profit);
        midSold = 0;

        if (bid.value > 0) {
            require(allowedBidTarget[bid.target], "ARB: bid target not allowed");
            require(bid.value <= maxBidWei, "ARB: bid above cap");
            IProxyBid(bid.target).proxyBid{value: bid.value}(bid.refundAddress, bid.refundCfg);
        }
    }

    // ------------------------------------------------------------------ callbacks
    function uniswapV3SwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data) external {
        _v3Callback(amount0Delta, amount1Delta, data);
    }

    function pancakeV3SwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data) external {
        _v3Callback(amount0Delta, amount1Delta, data);
    }

    /// PancakeSwap v2 flash swap callback (leg A only).
    function pancakeCall(address sender, uint256, uint256, bytes calldata data) external {
        require(expected != address(0) && msg.sender == expected && sender == address(this), "ARB: unexpected callback");
        (uint8 stage, Flash memory f) = abi.decode(data, (uint8, Flash));
        require(stage == STAGE_FLASH, "ARB: bad stage");
        _flash(f, f.amountIn);
    }

    function _v3Callback(int256 amount0Delta, int256 amount1Delta, bytes calldata data) internal {
        require(expected != address(0) && msg.sender == expected, "ARB: unexpected callback");
        uint256 owed = uint256(amount0Delta > 0 ? amount0Delta : amount1Delta);
        uint8 stage = abi.decode(data[:32], (uint8));
        if (stage == STAGE_FLASH) {
            (, Flash memory f) = abi.decode(data, (uint8, Flash));
            require(owed <= f.amountIn, "ARB: pool A asks too much");
            _flash(f, owed);
        } else {
            require(stage == STAGE_PAY && owed <= payCap, "ARB: pool B asks too much");
            (, address mid) = abi.decode(data, (uint8, address));
            require(IERC20V2(mid).transfer(msg.sender, owed), "ARB: payment failed");
        }
    }

    /// Inside pool A's callback: we now hold the mid token. Sell it on pool B, then repay pool A.
    function _flash(Flash memory f, uint256 owedA) internal {
        address poolA = msg.sender;
        uint256 midGot = IERC20V2(f.mid).balanceOf(address(this)) - f.midBefore;
        require(midGot > 0, "ARB: zero output");
        midSold = midGot;
        address back = _sell(f.b, f.mid, midGot);
        require(back == f.tokenIn, "ARB: route does not return to tokenIn");
        require(IERC20V2(f.tokenIn).balanceOf(address(this)) >= f.start + owedA + f.minProfit,
                "ARB: profit below minimum");
        expected = poolA;   // restore for the rest of pool A's swap (it calls no further callbacks)
        require(IERC20V2(f.tokenIn).transfer(poolA, owedA), "ARB: repay failed");
    }

    function _sell(Leg memory b, address tokenIn, uint256 amountIn) internal returns (address tokenOut) {
        bool zf;
        (tokenOut, zf) = _orient(b.pool, tokenIn);
        if (b.kind == V2) {
            uint256 out = _v2AmountOut(b.pool, zf, amountIn, b.feeBps);
            require(out > 0, "ARB: zero output");
            require(IERC20V2(tokenIn).transfer(b.pool, amountIn), "ARB: transfer failed");
            IV2PairV2(b.pool).swap(zf ? 0 : out, zf ? out : 0, address(this), new bytes(0));
        } else if (b.kind == V3) {
            expected = b.pool;
            payCap = amountIn;
            IV3PoolV2(b.pool).swap(address(this), zf, int256(amountIn),
                                   zf ? MIN_SQRT_RATIO + 1 : MAX_SQRT_RATIO - 1, abi.encode(STAGE_PAY, tokenIn));
            payCap = 0;
        } else {
            revert("ARB: unknown pool kind");
        }
    }

    // ------------------------------------------------------------------ helpers
    function _orient(address pool, address tokenIn) internal view returns (address tokenOut, bool zf) {
        address t0 = IV2PairV2(pool).token0();     // same selector on v2 pairs and v3 pools
        address t1 = IV2PairV2(pool).token1();
        require(tokenIn == t0 || tokenIn == t1, "ARB: token not in pool");
        zf = tokenIn == t0;
        tokenOut = zf ? t1 : t0;
    }

    function _v2AmountOut(address pool, bool zeroForOne, uint256 amountIn, uint16 feeBps)
        internal view returns (uint256) {
        (uint112 r0, uint112 r1, ) = IV2PairV2(pool).getReserves();
        (uint256 rIn, uint256 rOut) = zeroForOne ? (uint256(r0), uint256(r1)) : (uint256(r1), uint256(r0));
        uint256 inAfterFee = amountIn * (10000 - feeBps);
        return (inAfterFee * rOut) / (rIn * 10000 + inAfterFee);
    }
}
