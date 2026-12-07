import { setTimeout } from "timers/promises";


/**
 * BoundedExecutor behaves as a ThreadPoolExecutor which will block on
 * calls to submit() once the limit given as "bound" work items are queued for
 * execution.
 * @param bound - Integer - the maximum number of items in the work queue
 * @param maxWorkers - Integer - the size of the thread pool
 */
export class BoundedExecutor {
    private activeWorkers = 0;
    private pending = new Set<Promise<unknown>>();
    private queue: Array<() => Promise<void>> = [];
    private semaphore: number;
    private maxWorkers: number;
    private isShutdown: boolean = false;

    constructor(bound: number, maxWorkers: number) {
        this.semaphore = bound + maxWorkers;
        this.maxWorkers = maxWorkers;
    }

    /**
     * Submit a function for execution
     */
    submit<T>(fn: (...args: any[]) => T | Promise<T>, ...args: any[]): Promise<T> {
        if (this.isShutdown) {
            return Promise.reject(new Error('Executor has been shutdown'));
        }

        // Register each submission before yielding, including those waiting for queue capacity.
        const result: Promise<T> = this.enqueue(() => fn(...args)).finally(() => {
            this.pending.delete(result);
        });
        this.pending.add(result);
        return result;
    }

    private async enqueue<T>(fn: () => T | Promise<T>): Promise<T> {
        await this.acquireSemaphore();

        return new Promise<T>((resolve, reject) => {
            const task = async () => {
                try {
                    const result = await fn();
                    resolve(result);
                } catch (error) {
                    reject(error);
                } finally {
                    this.releaseSemaphore();
                }
            };

            if (this.activeWorkers < this.maxWorkers) {
                void this.runWorker(task);
            } else {
                // Queue the task
                this.queue.push(task);
            }
        });
    }

    /**
     * Stop accepting submissions and optionally wait for previously submitted tasks to settle.
     */
    async shutdown(wait: boolean = true): Promise<void> {
        this.isShutdown = true;

        if (wait) {
            await Promise.allSettled(this.pending);
        }
    }

    private async acquireSemaphore(): Promise<void> {
        while (this.semaphore <= 0) {
            await setTimeout(1);
        }
        this.semaphore--;
    }

    private releaseSemaphore(): void {
        this.semaphore++;
    }

    private async runWorker(initialTask: () => Promise<void>): Promise<void> {
        this.activeWorkers++;
        try {
            let currentTask: (() => Promise<void>) | undefined = initialTask;
            while (currentTask) {
                await currentTask();
                currentTask = this.queue.shift();
            }
        } finally {
            this.activeWorkers--;
        }
    }
}
