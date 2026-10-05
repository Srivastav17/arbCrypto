// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

interface IERC20 {
    function balanceOf(address account) external view returns (uint256);
    function transfer(address to, uint256 amount) external returns (bool);
}

interface IV2Pair {
    function token0() external view returns (address);
    function token1() external view returns (address);
    function getReserves() external view returns (uint112, uint112, uint32);
    function swap(uint256 amount0Out, uint256 amount1Out, address to, bytes calldata data) external;
}

interface IV3Pool {
    function token0() external view returns (address);
    function token1() external view returns (address);
    function swap(address recipient, bool zeroForOne, int256 amountSpecified, uint160 sqrtPriceLimitX96,
                  bytes calldata data) external returns (int256 amount0, int256 amount1);
}

/// @title ArbExecutor - two-leg atomic DEX arbitrage. For LOCAL FORK paper execution only.
/// @notice tokenIn -> pool A -> mid token -> pool B -> tokenIn, in ONE transaction.
///         Reverts unless (1) the mid-token output of leg A >= minMidOut  (slippage guard) and
///                        (2) the final tokenIn balance >= starting balance + minProfit (profit guard).
///         Swaps go straight to the pool contracts:
///           kind 0 = Uniswap-v2-style pair (PancakeSwap v2, BiSwap, ApeSwap) - feeBps = the pair's fee
///           kind 1 = v3 pool (PancakeSwap v3, Uniswap v3) - fee is applied by the pool itself
contract ArbExecutor {
    uint8 internal constant V2 = 0;
    uint8 internal constant V3 = 1;
    uint160 internal constant MIN_SQRT_RATIO = 4295128739;
    uint160 internal constant MAX_SQRT_RATIO = 1461446703485210103287273052203988822378723970342;

    struct Leg {
        uint8 kind;      // 0 = v2 pair, 1 = v3 pool
        address pool;
        uint16 feeBps;   // v2 only, e.g. 25 = 0.25%
    }

    address public immutable owner;
    address private activePool;   // the only address allowed to call a swap callback, set during a v3 swap

    event Executed(address indexed tokenIn, uint256 amountIn, address midToken, uint256 midOut,
                   uint256 amountOut, uint256 profit);

    constructor() {
        owner = msg.sender;
    }

    modifier onlyOwner() {
        require(msg.sender == owner, "ARB: not owner");
        _;
    }

    function execute(address tokenIn, uint256 amountIn, Leg calldata a, Leg calldata b, uint256 minMidOut,
                     uint256 minProfit) external onlyOwner returns (uint256 amountOut, uint256 profit) {
        uint256 start = IERC20(tokenIn).balanceOf(address(this));
        require(amountIn > 0 && start >= amountIn, "ARB: insufficient balance");

        (address midToken, uint256 midOut) = _swap(a, tokenIn, amountIn);
        require(midOut >= minMidOut, "ARB: slippage on leg A");

        address back;
        (back, amountOut) = _swap(b, midToken, midOut);
        require(back == tokenIn, "ARB: route does not return to tokenIn");

        uint256 end = IERC20(tokenIn).balanceOf(address(this));
        require(end >= start + minProfit, "ARB: profit below minimum");
        profit = end - start;
        emit Executed(tokenIn, amountIn, midToken, midOut, amountOut, profit);
    }

    function _swap(Leg calldata leg, address tokenIn, uint256 amountIn)
        internal returns (address tokenOut, uint256 received) {
        if (leg.kind == V2) return _swapV2(leg.pool, leg.feeBps, tokenIn, amountIn);
        if (leg.kind == V3) return _swapV3(leg.pool, tokenIn, amountIn);
        revert("ARB: unknown pool kind");
    }

    /// v2 pair: send the input first, then ask for the exact constant-product output (pair checks k).
    function _swapV2(address pool, uint16 feeBps, address tokenIn, uint256 amountIn)
        internal returns (address tokenOut, uint256 received) {
        bool zeroForOne;
        (tokenOut, zeroForOne) = _orient(IV2Pair(pool).token0(), IV2Pair(pool).token1(), tokenIn);
        uint256 out = _v2AmountOut(pool, zeroForOne, amountIn, feeBps);
        require(out > 0, "ARB: zero output");
        uint256 before = IERC20(tokenOut).balanceOf(address(this));
        require(IERC20(tokenIn).transfer(pool, amountIn), "ARB: transfer failed");
        IV2Pair(pool).swap(zeroForOne ? 0 : out, zeroForOne ? out : 0, address(this), new bytes(0));
        received = IERC20(tokenOut).balanceOf(address(this)) - before;
    }

    function _v2AmountOut(address pool, bool zeroForOne, uint256 amountIn, uint16 feeBps)
        internal view returns (uint256) {
        (uint112 r0, uint112 r1, ) = IV2Pair(pool).getReserves();
        (uint256 rIn, uint256 rOut) = zeroForOne ? (uint256(r0), uint256(r1)) : (uint256(r1), uint256(r0));
        uint256 inAfterFee = amountIn * (10000 - feeBps);
        return (inAfterFee * rOut) / (rIn * 10000 + inAfterFee);
    }

    /// v3 pool: exact-input swap; the pool pulls payment through the swap callback.
    function _swapV3(address pool, address tokenIn, uint256 amountIn)
        internal returns (address tokenOut, uint256 received) {
        bool zeroForOne;
        (tokenOut, zeroForOne) = _orient(IV3Pool(pool).token0(), IV3Pool(pool).token1(), tokenIn);
        uint256 before = IERC20(tokenOut).balanceOf(address(this));
        activePool = pool;
        IV3Pool(pool).swap(address(this), zeroForOne, int256(amountIn),
                           zeroForOne ? MIN_SQRT_RATIO + 1 : MAX_SQRT_RATIO - 1, abi.encode(tokenIn));
        activePool = address(0);
        received = IERC20(tokenOut).balanceOf(address(this)) - before;
    }

    function _orient(address t0, address t1, address tokenIn) internal pure returns (address tokenOut, bool zf) {
        require(tokenIn == t0 || tokenIn == t1, "ARB: token not in pool");
        zf = tokenIn == t0;
        tokenOut = zf ? t1 : t0;
    }

    function _pay(int256 amount0Delta, int256 amount1Delta, bytes calldata data) internal {
        require(activePool != address(0) && msg.sender == activePool, "ARB: unexpected callback");
        address tokenIn = abi.decode(data, (address));
        uint256 owed = uint256(amount0Delta > 0 ? amount0Delta : amount1Delta);
        require(IERC20(tokenIn).transfer(msg.sender, owed), "ARB: payment failed");
    }

    function uniswapV3SwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data) external {
        _pay(amount0Delta, amount1Delta, data);
    }

    function pancakeV3SwapCallback(int256 amount0Delta, int256 amount1Delta, bytes calldata data) external {
        _pay(amount0Delta, amount1Delta, data);
    }

    function withdraw(address token, address to, uint256 amount) external onlyOwner {
        require(IERC20(token).transfer(to, amount), "ARB: withdraw failed");
    }
}
